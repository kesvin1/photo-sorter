/**
 *
 * 与 PC 端 udp_tunnel.py / docs/udp_tunnel_protocol.md 逐字节一致：
 *   - 公钥 65B 未压缩点 0x04 || X(32B BE) || Y(32B BE)，解析时严格校验在 P-256 曲线上；
 *   - ECDH 共享密钥 Z = 标量乘结果点 x 坐标 32B 大端；
 *   - salt = host_nonce(16B) || client_nonce(16B)；
 *   - prk_punch = HMAC-SHA256(salt, Z)；prk_traffic = HMAC-SHA256(salt, Z || PIN_ascii)；
 *   - HKDF-Expand 派生 k_*（32B）与 nonce prefix_*（4B）；
 *   - AES-256-GCM：nonce = prefix(4B) || seq(8B BE)，AAD = "PSU1"，密文 || 16B tag。
 *
 * 本类只用标准 JDK 密码学 API（Android 与桌面 JDK 17 通用），不依赖任何 Android 类，
 * 因此可以在 PC 上用 C:\Android\jdk-17 直接编译跑固定向量自测（android/tools/TunnelCryptoSelfTest.java）。
 */
package com.photosorter.mobile;

import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.security.AlgorithmParameters;
import java.security.GeneralSecurityException;
import java.security.KeyFactory;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.security.MessageDigest;
import java.security.PrivateKey;
import java.security.PublicKey;
import java.security.SecureRandom;
import java.security.interfaces.ECPublicKey;
import java.security.spec.ECFieldFp;
import java.security.spec.ECGenParameterSpec;
import java.security.spec.ECParameterSpec;
import java.security.spec.ECPoint;
import java.security.spec.ECPrivateKeySpec;
import java.security.spec.ECPublicKeySpec;
import java.security.spec.EllipticCurve;
import java.util.Arrays;
import javax.crypto.Cipher;
import javax.crypto.KeyAgreement;
import javax.crypto.Mac;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.SecretKeySpec;

public final class TunnelCrypto {
    public static final int PROTOCOL_VERSION = 1;
    public static final String PROTOCOL_NAME = "photo-sorter-udp-v1";
    public static final byte[] AAD = "PSU1".getBytes(StandardCharsets.US_ASCII);
    public static final int KEY_BYTES = 32;
    public static final int NONCE_BYTES = 12;
    public static final int NONCE_PREFIX_BYTES = 4;
    public static final int TAG_BYTES = 16;
    public static final int MAX_PAYLOAD = 1200;
    public static final int MAX_DATAGRAM = NONCE_BYTES + MAX_PAYLOAD + TAG_BYTES; // 1228
    public static final int MAX_DATA_CHUNK = MAX_PAYLOAD - 13;                   // 1187
    public static final int SACK_WINDOW = 256;
    public static final int REPLAY_WINDOW = 1024;
    public static final String LABEL_K_PUNCH_C2S = "photo-sorter-udp-v1/punch-c2s";
    public static final String LABEL_K_PUNCH_S2C = "photo-sorter-udp-v1/punch-s2c";
    public static final String LABEL_K_C2S = "photo-sorter-udp-v1/traffic-c2s";
    public static final String LABEL_K_S2C = "photo-sorter-udp-v1/traffic-s2c";
    public static final String LABEL_PREFIX_PUNCH_C2S = "photo-sorter-udp-v1/nonce-punch-c2s";
    public static final String LABEL_PREFIX_PUNCH_S2C = "photo-sorter-udp-v1/nonce-punch-s2c";
    public static final String LABEL_PREFIX_C2S = "photo-sorter-udp-v1/nonce-traffic-c2s";
    public static final String LABEL_PREFIX_S2C = "photo-sorter-udp-v1/nonce-traffic-s2c";

    private TunnelCrypto() {
    }

    public static class CryptoFailure extends Exception {
        public CryptoFailure(String message) {
            super(message);
        }

        public CryptoFailure(String message, Throwable cause) {
            super(message, cause);
        }
    }

    public static final class ReplayFailure extends CryptoFailure {
        public ReplayFailure(String message) {
            super(message);
        }
    }

    /** P-256 域参数（secp256r1）。 */
    public static ECParameterSpec p256Params() throws CryptoFailure {
        try {
            AlgorithmParameters params = AlgorithmParameters.getInstance("EC");
            params.init(new ECGenParameterSpec("secp256r1"));
            return params.getParameterSpec(ECParameterSpec.class);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("无法取得 secp256r1 曲线参数: " + e.getMessage(), e);
        }
    }

    /** 65 字节未压缩公钥：0x04 || X(32B BE) || Y(32B BE)。 */
    public static byte[] encodePublicPoint(ECPoint point, ECParameterSpec spec) {
        byte[] out = new byte[65];
        out[0] = 0x04;
        byte[] x = toFixed(point.getAffineX(), 32);
        byte[] y = toFixed(point.getAffineY(), 32);
        System.arraycopy(x, 0, out, 1, 32);
        System.arraycopy(y, 0, out, 33, 32);
        return out;
    }

    public static byte[] toFixed(BigInteger value, int length) {
        byte[] raw = value.toByteArray();
        byte[] out = new byte[length];
        if (raw.length == length) {
            System.arraycopy(raw, 0, out, 0, length);
            return out;
        }
        if (raw.length == length + 1 && raw[0] == 0) {
            System.arraycopy(raw, 1, out, 0, length);
            return out;
        }
        if (raw.length < length) {
            System.arraycopy(raw, 0, out, length - raw.length, raw.length);
            return out;
        }
        System.arraycopy(raw, raw.length - length, out, 0, length);
        return out;
    }

    /** 解析 65 字节未压缩点并严格校验在 P-256 曲线上。 */
    public static ECPublicKey parsePublicKey(byte[] pub, ECParameterSpec spec) throws CryptoFailure {
        if (pub == null || pub.length != 65 || pub[0] != 0x04) {
            throw new CryptoFailure("公钥必须是 65 字节未压缩点（0x04 开头）");
        }
        BigInteger x = new BigInteger(1, Arrays.copyOfRange(pub, 1, 33));
        BigInteger y = new BigInteger(1, Arrays.copyOfRange(pub, 33, 65));
        EllipticCurve curve = spec.getCurve();
        BigInteger p = ((ECFieldFp) curve.getField()).getP();
        if (x.signum() < 0 || x.compareTo(p) >= 0 || y.signum() < 0 || y.compareTo(p) >= 0) {
            throw new CryptoFailure("公钥坐标越界");
        }
        BigInteger left = y.multiply(y).mod(p);
        BigInteger right = x.modPow(BigInteger.valueOf(3), p)
                .add(curve.getA().multiply(x)).add(curve.getB()).mod(p);
        if (!left.equals(right)) {
            throw new CryptoFailure("公钥点不在 P-256 曲线上");
        }
        try {
            ECPublicKeySpec keySpec = new ECPublicKeySpec(new ECPoint(x, y), spec);
            return (ECPublicKey) KeyFactory.getInstance("EC").generatePublic(keySpec);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("无法构造 EC 公钥: " + e.getMessage(), e);
        }
    }

    public static final class Identity {
        public final PrivateKey privateKey;
        public final PublicKey publicKey;
        public final byte[] publicBytes;
        public final byte[] privateScalar;

        Identity(PrivateKey privateKey, PublicKey publicKey, byte[] publicBytes,
                 byte[] privateScalar) {
            this.privateKey = privateKey;
            this.publicKey = publicKey;
            this.publicBytes = publicBytes;
            this.privateScalar = privateScalar;
        }
    }

    /** 生成一次性的临时 P-256 密钥对。 */
    public static Identity generateIdentity() throws CryptoFailure {
        try {
            KeyPairGenerator gen = KeyPairGenerator.getInstance("EC");
            gen.initialize(new ECGenParameterSpec("secp256r1"), new SecureRandom());
            KeyPair pair = gen.generateKeyPair();
            ECParameterSpec spec = p256Params();
            java.security.interfaces.ECPublicKey pub =
                    (java.security.interfaces.ECPublicKey) pair.getPublic();
            java.security.interfaces.ECPrivateKey priv =
                    (java.security.interfaces.ECPrivateKey) pair.getPrivate();
            byte[] pubBytes = encodePublicPoint(pub.getW(), spec);
            byte[] scalar = toFixed(priv.getS(), 32);
            return new Identity(pair.getPrivate(), pair.getPublic(), pubBytes, scalar);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("生成 EC 密钥对失败: " + e.getMessage(), e);
        }
    }

    /** 由 32 字节私钥标量构造身份（固定向量自测用）；同时用纯 BigInteger 算公钥点。 */
    public static Identity identityFromPrivateScalar(byte[] scalar32) throws CryptoFailure {
        ECParameterSpec spec = p256Params();
        BigInteger d = new BigInteger(1, scalar32);
        BigInteger n = spec.getOrder();
        if (d.signum() <= 0 || d.compareTo(n) >= 0) {
            throw new CryptoFailure("私钥标量越界");
        }
        ECPoint q = multiplyG(d, spec);
        byte[] pubBytes = encodePublicPoint(q, spec);
        try {
            KeyFactory kf = KeyFactory.getInstance("EC");
            PrivateKey priv = kf.generatePrivate(new ECPrivateKeySpec(d, spec));
            PublicKey pub = kf.generatePublic(
                    new ECPublicKeySpec(new ECPoint(q.getAffineX(), q.getAffineY()), spec));
            return new Identity(priv, pub, pubBytes, toFixed(d, 32));
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("构造 EC 密钥失败: " + e.getMessage(), e);
        }
    }

    /** P-256 标量乘（纯 BigInteger 仿射点加；仅自测/校验用，不在高频路径）。 */
    private static ECPoint multiplyG(BigInteger k, ECParameterSpec spec) throws CryptoFailure {
        EllipticCurve curve = spec.getCurve();
        BigInteger p = ((ECFieldFp) curve.getField()).getP();
        ECPoint result = ECPoint.POINT_INFINITY;
        ECPoint addend = spec.getGenerator();
        BigInteger scalar = k;
        while (scalar.signum() > 0) {
            if (scalar.testBit(0)) {
                result = pointAdd(result, addend, curve, p);
            }
            addend = pointAdd(addend, addend, curve, p);
            scalar = scalar.shiftRight(1);
        }
        if (result.equals(ECPoint.POINT_INFINITY)) {
            throw new CryptoFailure("公钥点为无穷远点");
        }
        return result;
    }

    private static ECPoint pointAdd(ECPoint p1, ECPoint p2, EllipticCurve curve, BigInteger p)
            throws CryptoFailure {
        if (p1.equals(ECPoint.POINT_INFINITY)) return p2;
        if (p2.equals(ECPoint.POINT_INFINITY)) return p1;
        BigInteger x1 = p1.getAffineX();
        BigInteger y1 = p1.getAffineY();
        BigInteger x2 = p2.getAffineX();
        BigInteger y2 = p2.getAffineY();
        BigInteger lambda;
        if (x1.equals(x2)) {
            if (y1.add(y2).mod(p).signum() == 0) return ECPoint.POINT_INFINITY;
            BigInteger num = x1.multiply(x1).multiply(BigInteger.valueOf(3)).add(curve.getA()).mod(p);
            BigInteger den = y1.shiftLeft(1).mod(p);
            try {
                lambda = num.multiply(den.modInverse(p)).mod(p);
            } catch (ArithmeticException e) {
                throw new CryptoFailure("点倍乘求逆失败", e);
            }
        } else {
            BigInteger num = y2.subtract(y1).mod(p);
            BigInteger den = x2.subtract(x1).mod(p);
            try {
                lambda = num.multiply(den.modInverse(p)).mod(p);
            } catch (ArithmeticException e) {
                throw new CryptoFailure("点加求逆失败", e);
            }
        }
        BigInteger x3 = lambda.multiply(lambda).subtract(x1).subtract(x2).mod(p);
        BigInteger y3 = lambda.multiply(x1.subtract(x3)).subtract(y1).mod(p);
        return new ECPoint(x3, y3);
    }

    /** ECDH 共享密钥 Z：32 字节大端 x 坐标。 */
    public static byte[] sharedSecret(Identity local, byte[] peerPublic65) throws CryptoFailure {
        ECParameterSpec spec = p256Params();
        ECPublicKey peer = parsePublicKey(peerPublic65, spec);
        try {
            KeyAgreement ka = KeyAgreement.getInstance("ECDH");
            ka.init(local.privateKey);
            ka.doPhase(peer, true);
            byte[] z = ka.generateSecret();
            if (z.length == 32) return z;
            if (z.length < 32) {
                byte[] out = new byte[32];
                System.arraycopy(z, 0, out, 32 - z.length, z.length);
                return out;
            }
            throw new CryptoFailure("ECDH 共享密钥长度非法: " + z.length);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("ECDH 计算失败: " + e.getMessage(), e);
        }
    }

    /** 公钥指纹：SHA-256(65B) 小写 hex 前 32 字符。 */
    public static String publicKeyFingerprint(byte[] pub65) throws CryptoFailure {
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256").digest(pub65);
            return hex(digest).substring(0, 32);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("SHA-256 不可用: " + e.getMessage(), e);
        }
    }

    // ------------------------------------------------------------------ HKDF-SHA256
    public static byte[] hmacSha256(byte[] key, byte[] data) throws CryptoFailure {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(key, "HmacSHA256"));
            return mac.doFinal(data);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("HMAC-SHA256 失败: " + e.getMessage(), e);
        }
    }

    public static byte[] hkdfExtract(byte[] salt, byte[] ikm) throws CryptoFailure {
        byte[] key = (salt == null || salt.length == 0) ? new byte[32] : salt;
        return hmacSha256(key, ikm);
    }

    public static byte[] hkdfExpand(byte[] prk, byte[] info, int length) throws CryptoFailure {
        if (length <= 0 || length > 255 * 32) {
            throw new CryptoFailure("HKDF 输出长度非法");
        }
        byte[] out = new byte[length];
        byte[] block = new byte[0];
        int counter = 1;
        int pos = 0;
        while (pos < length) {
            byte[] input = new byte[block.length + info.length + 1];
            System.arraycopy(block, 0, input, 0, block.length);
            System.arraycopy(info, 0, input, block.length, info.length);
            input[input.length - 1] = (byte) counter;
            block = hmacSha256(prk, input);
            int take = Math.min(block.length, length - pos);
            System.arraycopy(block, 0, out, pos, take);
            pos += take;
            counter += 1;
        }
        return out;
    }

    public static byte[] hkdfSha256(byte[] ikm, byte[] salt, byte[] info, int length)
            throws CryptoFailure {
        return hkdfExpand(hkdfExtract(salt, ikm), info, length);
    }

    public static final class SessionKeys {
        public final byte[] salt;
        public final byte[] prkPunch;
        public final byte[] prkTraffic;
        public final byte[] kPunchC2s;
        public final byte[] kPunchS2c;
        public final byte[] kC2s;
        public final byte[] kS2c;
        public final byte[] prefixPunchC2s;
        public final byte[] prefixPunchS2c;
        public final byte[] prefixC2s;
        public final byte[] prefixS2c;

        SessionKeys(byte[] salt, byte[] prkPunch, byte[] prkTraffic,
                    byte[] kPunchC2s, byte[] kPunchS2c, byte[] kC2s, byte[] kS2c,
                    byte[] prefixPunchC2s, byte[] prefixPunchS2c,
                    byte[] prefixC2s, byte[] prefixS2c) {
            this.salt = salt;
            this.prkPunch = prkPunch;
            this.prkTraffic = prkTraffic;
            this.kPunchC2s = kPunchC2s;
            this.kPunchS2c = kPunchS2c;
            this.kC2s = kC2s;
            this.kS2c = kS2c;
            this.prefixPunchC2s = prefixPunchC2s;
            this.prefixPunchS2c = prefixPunchS2c;
            this.prefixC2s = prefixC2s;
            this.prefixS2c = prefixS2c;
        }
    }

    /** 按协议 §4 派生全套会话密钥。 */
    public static SessionKeys deriveSessionKeys(byte[] sharedSecret, String pin,
                                                byte[] hostNonce, byte[] clientNonce)
            throws CryptoFailure {
        if (sharedSecret == null || sharedSecret.length != 32) {
            throw new CryptoFailure("ECDH 共享密钥必须 32 字节");
        }
        if (hostNonce == null || hostNonce.length != 16
                || clientNonce == null || clientNonce.length != 16) {
            throw new CryptoFailure("host_nonce / client_nonce 必须各 16 字节");
        }
        String pinText = pin == null ? "" : pin.trim();
        if (!pinText.matches("\\d{6}")) {
            throw new CryptoFailure("PIN 必须是 6 位数字");
        }
        byte[] pinBytes = pinText.getBytes(StandardCharsets.US_ASCII);
        byte[] salt = new byte[32];
        System.arraycopy(hostNonce, 0, salt, 0, 16);
        System.arraycopy(clientNonce, 0, salt, 16, 16);
        byte[] prkPunch = hkdfExtract(salt, sharedSecret);
        byte[] zPin = new byte[38];
        System.arraycopy(sharedSecret, 0, zPin, 0, 32);
        System.arraycopy(pinBytes, 0, zPin, 32, 6);
        byte[] prkTraffic = hkdfExtract(salt, zPin);
        return new SessionKeys(
                salt, prkPunch, prkTraffic,
                hkdfExpand(prkPunch, LABEL_K_PUNCH_C2S.getBytes(StandardCharsets.US_ASCII), 32),
                hkdfExpand(prkPunch, LABEL_K_PUNCH_S2C.getBytes(StandardCharsets.US_ASCII), 32),
                hkdfExpand(prkTraffic, LABEL_K_C2S.getBytes(StandardCharsets.US_ASCII), 32),
                hkdfExpand(prkTraffic, LABEL_K_S2C.getBytes(StandardCharsets.US_ASCII), 32),
                hkdfExpand(prkPunch, LABEL_PREFIX_PUNCH_C2S.getBytes(StandardCharsets.US_ASCII), 4),
                hkdfExpand(prkPunch, LABEL_PREFIX_PUNCH_S2C.getBytes(StandardCharsets.US_ASCII), 4),
                hkdfExpand(prkPunch, LABEL_PREFIX_C2S.getBytes(StandardCharsets.US_ASCII), 4),
                hkdfExpand(prkPunch, LABEL_PREFIX_S2C.getBytes(StandardCharsets.US_ASCII), 4));
    }

    // ------------------------------------------------------------------ AES-256-GCM
    public static byte[] aesGcmEncrypt(byte[] key, byte[] nonce, byte[] plaintext, byte[] aad)
            throws CryptoFailure {
        if (key == null || key.length != KEY_BYTES) throw new CryptoFailure("AES-256 需要 32 字节密钥");
        try {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(key, "AES"),
                    new GCMParameterSpec(TAG_BYTES * 8, nonce));
            if (aad != null && aad.length > 0) cipher.updateAAD(aad);
            return cipher.doFinal(plaintext);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("AES-GCM 加密失败: " + e.getMessage(), e);
        }
    }

    public static byte[] aesGcmDecrypt(byte[] key, byte[] nonce, byte[] cipherAndTag, byte[] aad)
            throws CryptoFailure {
        if (key == null || key.length != KEY_BYTES) throw new CryptoFailure("AES-256 需要 32 字节密钥");
        try {
            Cipher cipher = Cipher.getInstance("AES/GCM/NoPadding");
            cipher.init(Cipher.DECRYPT_MODE, new SecretKeySpec(key, "AES"),
                    new GCMParameterSpec(TAG_BYTES * 8, nonce));
            if (aad != null && aad.length > 0) cipher.updateAAD(aad);
            return cipher.doFinal(cipherAndTag);
        } catch (GeneralSecurityException e) {
            throw new CryptoFailure("AES-GCM 解密/认证失败: " + e.getMessage(), e);
        }
    }

    // ------------------------------------------------------------------ 防重放窗口 + 加密包
    public static final class ReplayWindow {
        private final int size;
        private final BigInteger mask;
        private long maxSeq = 0;
        private BigInteger bits = BigInteger.ZERO;

        public ReplayWindow(int size) {
            if (size < 64) throw new IllegalArgumentException("防重放窗口至少 64 包");
            this.size = size;
            this.mask = BigInteger.ONE.shiftLeft(size).subtract(BigInteger.ONE);
        }

        public synchronized boolean isFresh(long seq) {
            if (seq <= 0) return false;
            if (seq > maxSeq) return true;
            long diff = maxSeq - seq;
            return diff < size && !bits.testBit((int) diff);
        }

        public synchronized boolean mark(long seq) {
            if (seq <= 0) return false;
            if (seq > maxSeq) {
                long shift = seq - maxSeq;
                if (shift >= size) {
                    bits = BigInteger.ONE;
                } else {
                    bits = bits.shiftLeft((int) shift).or(BigInteger.ONE).and(mask);
                }
                maxSeq = seq;
                return true;
            }
            long diff = maxSeq - seq;
            if (diff >= size) return false;
            BigInteger bit = BigInteger.ONE.shiftLeft((int) diff);
            if (bits.and(bit).signum() != 0) return false;
            bits = bits.or(bit);
            return true;
        }

        public synchronized long maxSeq() {
            return maxSeq;
        }

        /** 32 字节 SACK 掩码：bit i（byte[i/8] 的 bit i%8）= 序号 max_seq - i 已收到。 */
        public synchronized byte[] sackMask() {
            byte[] out = new byte[SACK_WINDOW / 8];
            int limit = Math.min(SACK_WINDOW, size);
            for (int i = 0; i < limit; i += 1) {
                if (bits.testBit(i)) {
                    out[i / 8] |= (byte) (1 << (i % 8));
                }
            }
            return out;
        }
    }

    public static final class SealedPacket {
        public final byte[] datagram;
        public final long seq;

        SealedPacket(byte[] datagram, long seq) {
            this.datagram = datagram;
            this.seq = seq;
        }
    }

    public static final class OpenedPacket {
        public final byte[] plaintext;
        public final long seq;

        OpenedPacket(byte[] plaintext, long seq) {
            this.plaintext = plaintext;
            this.seq = seq;
        }
    }

    public static final class SackSnapshot {
        public final long maxSeq;
        public final byte[] mask;

        SackSnapshot(long maxSeq, byte[] mask) {
            this.maxSeq = maxSeq;
            this.mask = mask;
        }
    }

    /** 单方向加密上下文：nonce = prefix(4B) || seq(8B BE)，seq 从 1 严格 +1，AAD=PSU1。 */
    public static final class PacketCipher {
        private final byte[] key;
        private final byte[] prefix;
        private final ReplayWindow replay;
        private final Cipher encryptCipher;
        private final Cipher decryptCipher;
        private long sendSeq = 0;
        private long packetsSealed = 0;
        private long packetsOpened = 0;

        public PacketCipher(byte[] key, byte[] prefix, int replayWindow) throws CryptoFailure {
            if (key == null || key.length != KEY_BYTES) throw new CryptoFailure("PacketCipher 需要 32 字节密钥");
            if (prefix == null || prefix.length != NONCE_PREFIX_BYTES) {
                throw new CryptoFailure("PacketCipher 需要 4 字节 nonce prefix");
            }
            this.key = Arrays.copyOf(key, key.length);
            this.prefix = Arrays.copyOf(prefix, prefix.length);
            this.replay = new ReplayWindow(replayWindow);
            try {
                this.encryptCipher = Cipher.getInstance("AES/GCM/NoPadding");
                this.decryptCipher = Cipher.getInstance("AES/GCM/NoPadding");
            } catch (GeneralSecurityException e) {
                throw new CryptoFailure("AES-GCM 初始化失败: " + e.getMessage(), e);
            }
        }

        public synchronized SealedPacket seal(byte[] plaintext) throws CryptoFailure {
            if (plaintext == null || plaintext.length == 0) throw new CryptoFailure("不允许空明文帧");
            if (plaintext.length > MAX_PAYLOAD) {
                throw new CryptoFailure("明文超过 MAX_PAYLOAD=" + MAX_PAYLOAD);
            }
            long next = sendSeq + 1;
            if (next <= 0) throw new CryptoFailure("nonce 序号耗尽");
            byte[] nonce = new byte[NONCE_BYTES];
            System.arraycopy(prefix, 0, nonce, 0, 4);
            putU64(nonce, 4, next);
            byte[] ct;
            try {
                encryptCipher.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(key, "AES"),
                        new GCMParameterSpec(TAG_BYTES * 8, nonce));
                encryptCipher.updateAAD(AAD);
                ct = encryptCipher.doFinal(plaintext);
            } catch (GeneralSecurityException e) {
                throw new CryptoFailure("AES-GCM 加密失败: " + e.getMessage(), e);
            }
            byte[] datagram = new byte[NONCE_BYTES + ct.length];
            System.arraycopy(nonce, 0, datagram, 0, NONCE_BYTES);
            System.arraycopy(ct, 0, datagram, NONCE_BYTES, ct.length);
            sendSeq = next;
            packetsSealed += 1;
            return new SealedPacket(datagram, next);
        }

        public synchronized OpenedPacket open(byte[] datagram) throws CryptoFailure {
            if (datagram == null || datagram.length < NONCE_BYTES + TAG_BYTES) {
                throw new CryptoFailure("UDP 包过短");
            }
            if (datagram.length > MAX_DATAGRAM) {
                throw new CryptoFailure("UDP 包超过最大长度");
            }
            for (int i = 0; i < NONCE_PREFIX_BYTES; i += 1) {
                if (datagram[i] != prefix[i]) {
                    throw new CryptoFailure("nonce prefix 不匹配");
                }
            }
            long seq = getU64(datagram, NONCE_PREFIX_BYTES);
            if (!replay.isFresh(seq)) {
                throw new ReplayFailure("重复包或过旧序号（seq=" + seq + "）");
            }
            byte[] nonce = Arrays.copyOfRange(datagram, 0, NONCE_BYTES);
            byte[] ct = Arrays.copyOfRange(datagram, NONCE_BYTES, datagram.length);
            byte[] plaintext;
            try {
                decryptCipher.init(Cipher.DECRYPT_MODE, new SecretKeySpec(key, "AES"),
                        new GCMParameterSpec(TAG_BYTES * 8, nonce));
                decryptCipher.updateAAD(AAD);
                plaintext = decryptCipher.doFinal(ct);
            } catch (GeneralSecurityException e) {
                throw new CryptoFailure("AES-GCM 解密/认证失败: " + e.getMessage(), e);
            }
            if (!replay.mark(seq)) {
                throw new ReplayFailure("重复包（seq=" + seq + "）");
            }
            packetsOpened += 1;
            return new OpenedPacket(plaintext, seq);
        }

        public synchronized SackSnapshot sackSnapshot() {
            return new SackSnapshot(replay.maxSeq(), replay.sackMask());
        }

        public synchronized long lastSendSeq() {
            return sendSeq;
        }

        public synchronized long packetsOpened() {
            return packetsOpened;
        }

        public synchronized long packetsSealed() {
            return packetsSealed;
        }
    }

    // ------------------------------------------------------------------ 编解码小工具
    public static void putU16(byte[] out, int offset, int value) {
        out[offset] = (byte) ((value >>> 8) & 0xFF);
        out[offset + 1] = (byte) (value & 0xFF);
    }

    public static void putU32(byte[] out, int offset, long value) {
        out[offset] = (byte) ((value >>> 24) & 0xFF);
        out[offset + 1] = (byte) ((value >>> 16) & 0xFF);
        out[offset + 2] = (byte) ((value >>> 8) & 0xFF);
        out[offset + 3] = (byte) (value & 0xFF);
    }

    public static void putU64(byte[] out, int offset, long value) {
        out[offset] = (byte) ((value >>> 56) & 0xFF);
        out[offset + 1] = (byte) ((value >>> 48) & 0xFF);
        out[offset + 2] = (byte) ((value >>> 40) & 0xFF);
        out[offset + 3] = (byte) ((value >>> 32) & 0xFF);
        out[offset + 4] = (byte) ((value >>> 24) & 0xFF);
        out[offset + 5] = (byte) ((value >>> 16) & 0xFF);
        out[offset + 6] = (byte) ((value >>> 8) & 0xFF);
        out[offset + 7] = (byte) (value & 0xFF);
    }

    public static int getU16(byte[] data, int offset) {
        return ((data[offset] & 0xFF) << 8) | (data[offset + 1] & 0xFF);
    }

    public static long getU32(byte[] data, int offset) {
        return ((long) (data[offset] & 0xFF) << 24)
                | ((long) (data[offset + 1] & 0xFF) << 16)
                | ((long) (data[offset + 2] & 0xFF) << 8)
                | (long) (data[offset + 3] & 0xFF);
    }

    public static long getU64(byte[] data, int offset) {
        return ((long) (data[offset] & 0xFF) << 56)
                | ((long) (data[offset + 1] & 0xFF) << 48)
                | ((long) (data[offset + 2] & 0xFF) << 40)
                | ((long) (data[offset + 3] & 0xFF) << 32)
                | ((long) (data[offset + 4] & 0xFF) << 24)
                | ((long) (data[offset + 5] & 0xFF) << 16)
                | ((long) (data[offset + 6] & 0xFF) << 8)
                | (long) (data[offset + 7] & 0xFF);
    }

    private static final char[] HEX = "0123456789abcdef".toCharArray();

    public static String hex(byte[] data) {
        if (data == null) return "";
        char[] out = new char[data.length * 2];
        for (int i = 0; i < data.length; i += 1) {
            int v = data[i] & 0xFF;
            out[i * 2] = HEX[v >>> 4];
            out[i * 2 + 1] = HEX[v & 0x0F];
        }
        return new String(out);
    }

    public static byte[] fromHex(String text) throws CryptoFailure {
        if (text == null) throw new CryptoFailure("hex 为空");
        String s = text.trim();
        if ((s.length() & 1) != 0) throw new CryptoFailure("hex 长度必须为偶数");
        byte[] out = new byte[s.length() / 2];
        for (int i = 0; i < out.length; i += 1) {
            int hi = Character.digit(s.charAt(i * 2), 16);
            int lo = Character.digit(s.charAt(i * 2 + 1), 16);
            if (hi < 0 || lo < 0) throw new CryptoFailure("hex 含非法字符");
            out[i] = (byte) ((hi << 4) | lo);
        }
        return out;
    }

    private static final char[] B64_ALPHABET =
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/".toCharArray();

    public static String base64Encode(byte[] data) {
        if (data == null) return "";
        StringBuilder sb = new StringBuilder((data.length + 2) / 3 * 4);
        int i = 0;
        while (i + 2 < data.length) {
            int n = ((data[i] & 0xFF) << 16) | ((data[i + 1] & 0xFF) << 8) | (data[i + 2] & 0xFF);
            sb.append(B64_ALPHABET[(n >>> 18) & 63]).append(B64_ALPHABET[(n >>> 12) & 63])
                    .append(B64_ALPHABET[(n >>> 6) & 63]).append(B64_ALPHABET[n & 63]);
            i += 3;
        }
        int rem = data.length - i;
        if (rem == 1) {
            int n = (data[i] & 0xFF) << 16;
            sb.append(B64_ALPHABET[(n >>> 18) & 63]).append(B64_ALPHABET[(n >>> 12) & 63])
                    .append("==");
        } else if (rem == 2) {
            int n = ((data[i] & 0xFF) << 16) | ((data[i + 1] & 0xFF) << 8);
            sb.append(B64_ALPHABET[(n >>> 18) & 63]).append(B64_ALPHABET[(n >>> 12) & 63])
                    .append(B64_ALPHABET[(n >>> 6) & 63]).append('=');
        }
        return sb.toString();
    }

    public static byte[] base64Decode(String text) throws CryptoFailure {
        if (text == null) throw new CryptoFailure("base64 为空");
        int[] table = new int[128];
        Arrays.fill(table, -1);
        for (int i = 0; i < B64_ALPHABET.length; i += 1) table[B64_ALPHABET[i]] = i;
        java.io.ByteArrayOutputStream out = new java.io.ByteArrayOutputStream();
        int buffer = 0;
        int bits = 0;
        boolean sawPad = false;
        int count = 0;
        for (int i = 0; i < text.length(); i += 1) {
            char c = text.charAt(i);
            if (c == ' ' || c == '\r' || c == '\n' || c == '\t') continue;
            if (c == '=') {
                sawPad = true;
                count += 1;
                continue;
            }
            if (sawPad) throw new CryptoFailure("base64 填充符位置非法");
            if (c >= 128 || table[c] < 0) throw new CryptoFailure("base64 含非法字符");
            buffer = (buffer << 6) | table[c];
            bits += 6;
            count += 1;
            if (bits >= 8) {
                bits -= 8;
                out.write((buffer >>> bits) & 0xFF);
            }
        }
        if (count % 4 != 0) throw new CryptoFailure("base64 长度非法");
        if (out.size() == 0 && count > 0) throw new CryptoFailure("base64 内容为空");
        return out.toByteArray();
    }

    public static byte[] randomBytes(int length) {
        byte[] out = new byte[length];
        new SecureRandom().nextBytes(out);
        return out;
    }
}
