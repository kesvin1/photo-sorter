/**
 * 公共信令端到端加密跨端固定向量自测（Python ↔ Java 必须逐字节一致）。
 * 用桌面 JDK 直接编译运行：
 *   javac -encoding UTF-8 -d <out> TunnelCrypto.java MiniJson.java PublicSignalClient.java PublicSignalCryptoSelfTest.java
 *   java -cp <out> com.photosorter.mobile.PublicSignalCryptoSelfTest
 */
package com.photosorter.mobile;

import java.util.Map;

public final class PublicSignalCryptoSelfTest {
    private static final String TOPIC = "photosorter/v1/7a49be2f33db99fb38dff55b";
    private static final String KEYHEX = "47af6b4be0470ea616ab26cc6afb00ebfbb43db2346c93887392e65fb7e67f2e";
    private static final String WIRE = "{\"v\":1,\"id\":\"0011223344556677\",\"n\":\"AAECAwQFBgcICQoL\","
            + "\"c\":\"CtBnrYkXpJZc1A60UZSQo3mVztlqDgil0BDrmx+lnEuVe+kAw5vD1fM6kcE4mOArTMrkszJ9K/XgwWN4"
            + "hIt48pk7T/ZtsvpXVI3H1kOJyESydkgBxErSh0YcWlQ+3qndkBYsar2bCIm0SSmZhO6f5fWuKiMk\"}";

    public static void main(String[] args) {
        PublicSignalClient client = new PublicSignalClient("TESTCODE24");
        String topic = PublicSignalClient.buildTopic("TESTCODE24");
        if (!TOPIC.equals(topic)) {
            throw new AssertionError("topic mismatch: " + topic);
        }
        String keyHex = TunnelCrypto.hex(PublicSignalClient.buildKey("TESTCODE24"));
        if (!KEYHEX.equals(keyHex)) {
            throw new AssertionError("key mismatch: " + keyHex);
        }
        Map<String, Object> plain = client.openForTest(WIRE);
        if (plain == null) throw new AssertionError("decrypt python vector failed");
        if (!"c-1".equals(MiniJson.str(plain, "client_id", ""))) {
            throw new AssertionError("client_id mismatch: " + MiniJson.stringify(plain));
        }
        Map<String, Object> payload = MiniJson.map(plain.get("payload"));
        if (payload == null || MiniJson.num(payload, "port", 0) != 5000
                || !"udp_offer".equals(MiniJson.str(payload, "type", ""))) {
            throw new AssertionError("payload mismatch: " + MiniJson.stringify(plain));
        }
        PublicSignalClient wrong = new PublicSignalClient("TESTCODE25");
        if (wrong.openForTest(WIRE) != null) {
            throw new AssertionError("wrong code must not decrypt");
        }
        System.out.println("PublicSignalCryptoSelfTest PASS topic=" + topic + " key=" + keyHex.substring(0, 12) + "…");
    }
}
