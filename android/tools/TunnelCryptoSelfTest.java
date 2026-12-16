/**
 *
 * 校验 docs/udp_tunnel_protocol.md §6 的固定向量：
 *   Z / prk_punch / prk_traffic / k_punch_c2s / k_punch_s2c / k_c2s / k_s2c / prefix_* / 公钥指纹
 * 以及 RFC 5869 Test Case 1 的 HKDF-SHA256 与 AES-256-GCM / 防重放窗口行为。
 */
package com.photosorter.mobile;

import java.util.Arrays;

public final class TunnelCryptoSelfTest {
    private static int checks = 0;

    private static void check(String name, String actual, String expected) {
        checks += 1;
        if (!expected.equals(actual)) {
            System.err.println("FAIL " + name);
            System.err.println("  expected=" + expected);
            System.err.println("  actual  =" + actual);
            throw new AssertionError(name);
        }
        System.out.println("PASS " + name + " = " + actual);
    }

    private static void checkTrue(String name, boolean cond) {
        checks += 1;
        if (!cond) {
            System.err.println("FAIL " + name);
            throw new AssertionError(name);
        }
        System.out.println("PASS " + name);
    }

    public static void main(String[] args) throws Exception {
        final String dA = "a228ddd36f532418b1066268d78618c721aa3a828727207bd30184483078046c";
        final String dB = "371fc65d9b5d5f809ec686394da0b6b674d51abbe2c20e84e0793910b2db72e3";
        final String pubA =
                "0402fc40524b8e8f00de21ae6a8897f7c1ffea9c17d7031466e3fed5ab825df240"
                        + "01fac3e243cbc27f24b98bfca84b14945cb454b3cb82ebc7fc036a86f79432f0";
        final String pubB =
                "0473e10165ae3f4923da482dd575ad66a27df860319c5d1cba0014e163a34adb2a"
                        + "a152f4a238aacf9d1b9d402154e70de404c4feeb344221c1fe19764f4cb2d4dc";
        final String z = "fb0bac40f0ae1f4780a42453b277b89b00aac5f46175426267c10262f790524e";
        final String prkPunch = "584c70a43448188ef6fc6b92be54996210754afda703a2e261921ff0e07bb77c";
        final String prkTraffic = "c75fcfe885be7f02d5dfea8bcbbb0fb5a81dcf157f737fdc68ee8130475a0f16";
        final String kPunchC2s = "028a90a8bb3d5af9a1af7fe06f3a3441dd5e5fa53ccf62b32add65b5f5919b02";
        final String kPunchS2c = "5122031a7384482fba262ad50be298a18c445cf208e6a42923bbe872cbdff0ab";
        final String kC2s = "9715f6fc7a4ce751b8817b524d5ba942005fe098db8a3b8108775cb85bdfafec";
        final String kS2c = "319dc61f01e4146c8a5c2f49850b02b5c6fed95477759c47f4bb4033fc4a3c8e";
        final String pPunchC2s = "a5ea12e0";
        final String pPunchS2c = "e7f9a434";
        final String pC2s = "debe9306";
        final String pS2c = "9c19b850";
        final String hostNonce = "000102030405060708090a0b0c0d0e0f";
        final String clientNonce = "101112131415161718191a1b1c1d1e1f";

        TunnelCrypto.Identity idA = TunnelCrypto.identityFromPrivateScalar(TunnelCrypto.fromHex(dA));
        TunnelCrypto.Identity idB = TunnelCrypto.identityFromPrivateScalar(TunnelCrypto.fromHex(dB));
        check("pubA", TunnelCrypto.hex(idA.publicBytes), pubA);
        check("pubB", TunnelCrypto.hex(idB.publicBytes), pubB);
        check("fingerprint(pubA)", TunnelCrypto.publicKeyFingerprint(idA.publicBytes),
                "ed6df4c626e71f26f810982bb8fd46dc");

        byte[] zAB = TunnelCrypto.sharedSecret(idA, TunnelCrypto.fromHex(pubB));
        byte[] zBA = TunnelCrypto.sharedSecret(idB, TunnelCrypto.fromHex(pubA));
        check("Z(A,B)", TunnelCrypto.hex(zAB), z);
        check("Z(B,A)", TunnelCrypto.hex(zBA), z);

        TunnelCrypto.SessionKeys keys = TunnelCrypto.deriveSessionKeys(
                zAB, "123456", TunnelCrypto.fromHex(hostNonce),
                TunnelCrypto.fromHex(clientNonce));
        check("prk_punch", TunnelCrypto.hex(keys.prkPunch), prkPunch);
        check("prk_traffic", TunnelCrypto.hex(keys.prkTraffic), prkTraffic);
        check("k_punch_c2s", TunnelCrypto.hex(keys.kPunchC2s), kPunchC2s);
        check("k_punch_s2c", TunnelCrypto.hex(keys.kPunchS2c), kPunchS2c);
        check("k_c2s", TunnelCrypto.hex(keys.kC2s), kC2s);
        check("k_s2c", TunnelCrypto.hex(keys.kS2c), kS2c);
        check("prefix_punch_c2s", TunnelCrypto.hex(keys.prefixPunchC2s), pPunchC2s);
        check("prefix_punch_s2c", TunnelCrypto.hex(keys.prefixPunchS2c), pPunchS2c);
        check("prefix_c2s", TunnelCrypto.hex(keys.prefixC2s), pC2s);
        check("prefix_s2c", TunnelCrypto.hex(keys.prefixS2c), pS2c);

        // RFC 5869 Test Case 1
        byte[] ikm = new byte[22];
        Arrays.fill(ikm, (byte) 0x0b);
        byte[] salt = TunnelCrypto.fromHex("000102030405060708090a0b0c");
        byte[] info = TunnelCrypto.fromHex("f0f1f2f3f4f5f6f7f8f9");
        byte[] okm = TunnelCrypto.hkdfSha256(ikm, salt, info, 42);
        check("RFC5869-TC1", TunnelCrypto.hex(okm),
                "3cb25f25faacd57a90434f64d0362f2a2d2d0a90cf1a5a4c5db02d56ecc4c5bf"
                        + "34007208d5b887185865");

        // 随机密钥对 + ECDH 双向一致 + 公钥在曲线上校验
        TunnelCrypto.Identity r1 = TunnelCrypto.generateIdentity();
        TunnelCrypto.Identity r2 = TunnelCrypto.generateIdentity();
        checkTrue("generateIdentity pub65", r1.publicBytes.length == 65 && r1.publicBytes[0] == 4);
        byte[] rz1 = TunnelCrypto.sharedSecret(r1, r2.publicBytes);
        byte[] rz2 = TunnelCrypto.sharedSecret(r2, r1.publicBytes);
        check("random ECDH shared", TunnelCrypto.hex(rz1), TunnelCrypto.hex(rz2));
        byte[] badPub = Arrays.copyOf(r1.publicBytes, 65);
        badPub[64] ^= 0x01;
        boolean rejected = false;
        try {
            TunnelCrypto.parsePublicKey(badPub, TunnelCrypto.p256Params());
        } catch (TunnelCrypto.CryptoFailure expected) {
            rejected = true;
        }
        checkTrue("off-curve pubkey rejected", rejected);

        // AES-256-GCM + PacketCipher 行为
        TunnelCrypto.PacketCipher sender = new TunnelCrypto.PacketCipher(keys.kC2s, keys.prefixC2s, 1024);
        TunnelCrypto.PacketCipher receiver = new TunnelCrypto.PacketCipher(keys.kC2s, keys.prefixC2s, 1024);
        byte[] frame = new byte[] {0x15};
        TunnelCrypto.SealedPacket sealed = sender.seal(frame);
        check("sealed seq", String.valueOf(sealed.seq), "1");
        check("sealed nonce prefix", TunnelCrypto.hex(Arrays.copyOfRange(sealed.datagram, 0, 4)), pC2s);
        check("sealed nonce seq", TunnelCrypto.hex(
                Arrays.copyOfRange(sealed.datagram, 4, 12)), "0000000000000001");
        checkTrue("sealed len < MAX_DATAGRAM", sealed.datagram.length <= TunnelCrypto.MAX_DATAGRAM);
        TunnelCrypto.OpenedPacket opened = receiver.open(sealed.datagram);
        check("opened plaintext", TunnelCrypto.hex(opened.plaintext), "15");
        boolean replayRejected = false;
        try {
            receiver.open(sealed.datagram);
        } catch (TunnelCrypto.ReplayFailure expected) {
            replayRejected = true;
        }
        checkTrue("replay rejected", replayRejected);
        TunnelCrypto.PacketCipher wrongKey = new TunnelCrypto.PacketCipher(
                keys.kS2c, keys.prefixC2s, 1024);
        TunnelCrypto.SealedPacket sealed2 = sender.seal(new byte[] {0x15});
        boolean tamperRejected = false;
        try {
            wrongKey.open(sealed2.datagram);
        } catch (TunnelCrypto.CryptoFailure expected) {
            tamperRejected = true;
        }
        checkTrue("wrong key rejected", tamperRejected);
        checkTrue("failed decrypt did not advance replay window",
                receiver.open(sealed2.datagram).seq == 2);
        byte[] huge = new byte[TunnelCrypto.MAX_PAYLOAD + 1];
        boolean tooLargeRejected = false;
        try {
            sender.seal(huge);
        } catch (TunnelCrypto.CryptoFailure expected) {
            tooLargeRejected = true;
        }
        checkTrue("payload > MAX_PAYLOAD rejected", tooLargeRejected);

        // Base64 往返
        byte[] bin = new byte[] {0, 1, 2, (byte) 0xFA, (byte) 0xFF, 65, 66};
        check("base64 roundtrip", TunnelCrypto.hex(
                TunnelCrypto.base64Decode(TunnelCrypto.base64Encode(bin))),
                TunnelCrypto.hex(bin));

        System.out.println("TunnelCrypto self-test OK (" + checks + " checks)");
    }
}
