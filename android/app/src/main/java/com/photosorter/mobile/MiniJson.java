/**
 *
 * 不依赖 org.json 或 Android 任何类，保证 NativeUdpTunnel 可在桌面 JDK 17 上直接编译并做
 * 真实 UDP 回环互通测试；支持对象、数组、字符串（含 \\uXXXX 转义）、数字、布尔、null。
 */
package com.photosorter.mobile;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

public final class MiniJson {
    private MiniJson() {
    }

    public static Object parse(String text) {
        if (text == null) return null;
        Parser p = new Parser(text);
        p.skipWs();
        Object value = p.parseValue();
        p.skipWs();
        if (p.pos != p.text.length()) {
            throw new IllegalArgumentException("JSON 末尾有多余内容");
        }
        return value;
    }

    @SuppressWarnings("unchecked")
    public static Map<String, Object> parseObject(String text) {
        Object value = parse(text);
        if (value instanceof Map) return (Map<String, Object>) value;
        throw new IllegalArgumentException("JSON 不是对象");
    }

    public static String stringify(Object value) {
        StringBuilder sb = new StringBuilder();
        write(sb, value);
        return sb.toString();
    }

    public static String quote(String text) {
        StringBuilder sb = new StringBuilder();
        writeString(sb, text == null ? "" : text);
        return sb.toString();
    }

    private static void write(StringBuilder sb, Object value) {
        if (value == null) {
            sb.append("null");
        } else if (value instanceof String) {
            writeString(sb, (String) value);
        } else if (value instanceof Boolean) {
            sb.append(((Boolean) value) ? "true" : "false");
        } else if (value instanceof Number) {
            if (value instanceof Double || value instanceof Float) {
                double d = ((Number) value).doubleValue();
                if (Double.isNaN(d) || Double.isInfinite(d)) sb.append("null");
                else sb.append(d);
            } else {
                sb.append(value.toString());
            }
        } else if (value instanceof Map) {
            sb.append('{');
            boolean first = true;
            for (Object entryObj : ((Map<?, ?>) value).entrySet()) {
                Map.Entry<?, ?> entry = (Map.Entry<?, ?>) entryObj;
                if (!first) sb.append(',');
                first = false;
                writeString(sb, String.valueOf(entry.getKey()));
                sb.append(':');
                write(sb, entry.getValue());
            }
            sb.append('}');
        } else if (value instanceof Iterable) {
            sb.append('[');
            boolean first = true;
            for (Object item : (Iterable<?>) value) {
                if (!first) sb.append(',');
                first = false;
                write(sb, item);
            }
            sb.append(']');
        } else {
            writeString(sb, String.valueOf(value));
        }
    }

    private static void writeString(StringBuilder sb, String text) {
        sb.append('"');
        for (int i = 0; i < text.length(); i += 1) {
            char c = text.charAt(i);
            switch (c) {
                case '"': sb.append("\\\""); break;
                case '\\': sb.append("\\\\"); break;
                case '\b': sb.append("\\b"); break;
                case '\f': sb.append("\\f"); break;
                case '\n': sb.append("\\n"); break;
                case '\r': sb.append("\\r"); break;
                case '\t': sb.append("\\t"); break;
                default:
                    if (c < 0x20) {
                        sb.append(String.format("\\u%04x", (int) c));
                    } else {
                        sb.append(c);
                    }
            }
        }
        sb.append('"');
    }

    public static String str(Map<String, Object> obj, String key, String fallback) {
        if (obj == null) return fallback;
        Object v = obj.get(key);
        return v == null ? fallback : String.valueOf(v);
    }

    public static long num(Map<String, Object> obj, String key, long fallback) {
        if (obj == null) return fallback;
        Object v = obj.get(key);
        if (v instanceof Number) return ((Number) v).longValue();
        if (v instanceof String) {
            try {
                return Long.parseLong(((String) v).trim());
            } catch (NumberFormatException ignored) {
                return fallback;
            }
        }
        return fallback;
    }

    @SuppressWarnings("unchecked")
    public static List<Object> list(Map<String, Object> obj, String key) {
        if (obj == null) return null;
        Object v = obj.get(key);
        return v instanceof List ? (List<Object>) v : null;
    }

    @SuppressWarnings("unchecked")
    public static Map<String, Object> map(Object value) {
        return value instanceof Map ? (Map<String, Object>) value : null;
    }

    private static final class Parser {
        final String text;
        int pos = 0;

        Parser(String text) {
            this.text = text;
        }

        void skipWs() {
            while (pos < text.length()) {
                char c = text.charAt(pos);
                if (c == ' ' || c == '\t' || c == '\r' || c == '\n') pos += 1;
                else break;
            }
        }

        Object parseValue() {
            skipWs();
            if (pos >= text.length()) throw new IllegalArgumentException("JSON 意外结束");
            char c = text.charAt(pos);
            if (c == '{') return parseObject();
            if (c == '[') return parseArray();
            if (c == '"') return parseString();
            if (c == 't') {
                expect("true");
                return Boolean.TRUE;
            }
            if (c == 'f') {
                expect("false");
                return Boolean.FALSE;
            }
            if (c == 'n') {
                expect("null");
                return null;
            }
            return parseNumber();
        }

        void expect(String word) {
            if (!text.startsWith(word, pos)) {
                throw new IllegalArgumentException("JSON 非法字面量，位置 " + pos);
            }
            pos += word.length();
        }

        Map<String, Object> parseObject() {
            Map<String, Object> out = new LinkedHashMap<>();
            pos += 1; // {
            skipWs();
            if (pos < text.length() && text.charAt(pos) == '}') {
                pos += 1;
                return out;
            }
            for (;;) {
                skipWs();
                if (pos >= text.length() || text.charAt(pos) != '"') {
                    throw new IllegalArgumentException("JSON 对象键必须是字符串，位置 " + pos);
                }
                String key = parseString();
                skipWs();
                if (pos >= text.length() || text.charAt(pos) != ':') {
                    throw new IllegalArgumentException("JSON 对象缺少冒号，位置 " + pos);
                }
                pos += 1;
                out.put(key, parseValue());
                skipWs();
                if (pos >= text.length()) throw new IllegalArgumentException("JSON 对象未闭合");
                char c = text.charAt(pos);
                if (c == ',') {
                    pos += 1;
                    continue;
                }
                if (c == '}') {
                    pos += 1;
                    return out;
                }
                throw new IllegalArgumentException("JSON 对象分隔符非法，位置 " + pos);
            }
        }

        List<Object> parseArray() {
            List<Object> out = new ArrayList<>();
            pos += 1; // [
            skipWs();
            if (pos < text.length() && text.charAt(pos) == ']') {
                pos += 1;
                return out;
            }
            for (;;) {
                out.add(parseValue());
                skipWs();
                if (pos >= text.length()) throw new IllegalArgumentException("JSON 数组未闭合");
                char c = text.charAt(pos);
                if (c == ',') {
                    pos += 1;
                    continue;
                }
                if (c == ']') {
                    pos += 1;
                    return out;
                }
                throw new IllegalArgumentException("JSON 数组分隔符非法，位置 " + pos);
            }
        }

        String parseString() {
            pos += 1; // opening quote
            StringBuilder sb = new StringBuilder();
            while (pos < text.length()) {
                char c = text.charAt(pos);
                pos += 1;
                if (c == '"') return sb.toString();
                if (c == '\\') {
                    if (pos >= text.length()) throw new IllegalArgumentException("JSON 转义未结束");
                    char esc = text.charAt(pos);
                    pos += 1;
                    switch (esc) {
                        case '"': sb.append('"'); break;
                        case '\\': sb.append('\\'); break;
                        case '/': sb.append('/'); break;
                        case 'b': sb.append('\b'); break;
                        case 'f': sb.append('\f'); break;
                        case 'n': sb.append('\n'); break;
                        case 'r': sb.append('\r'); break;
                        case 't': sb.append('\t'); break;
                        case 'u':
                            if (pos + 4 > text.length()) {
                                throw new IllegalArgumentException("JSON \\u 转义不足 4 位");
                            }
                            try {
                                sb.append((char) Integer.parseInt(text.substring(pos, pos + 4), 16));
                            } catch (NumberFormatException e) {
                                throw new IllegalArgumentException("JSON \\u 转义非法");
                            }
                            pos += 4;
                            break;
                        default:
                            throw new IllegalArgumentException("JSON 未知转义 \\" + esc);
                    }
                } else {
                    sb.append(c);
                }
            }
            throw new IllegalArgumentException("JSON 字符串未闭合");
        }

        Object parseNumber() {
            int start = pos;
            while (pos < text.length()) {
                char c = text.charAt(pos);
                if ((c >= '0' && c <= '9') || c == '-' || c == '+' || c == '.'
                        || c == 'e' || c == 'E') {
                    pos += 1;
                } else {
                    break;
                }
            }
            if (start == pos) throw new IllegalArgumentException("JSON 非法值，位置 " + start);
            String raw = text.substring(start, pos);
            if (raw.indexOf('.') < 0 && raw.indexOf('e') < 0 && raw.indexOf('E') < 0) {
                try {
                    return Long.parseLong(raw);
                } catch (NumberFormatException ignored) {
                    // 落到 double
                }
            }
            try {
                return Double.parseDouble(raw);
            } catch (NumberFormatException e) {
                throw new IllegalArgumentException("JSON 数字非法: " + raw);
            }
        }
    }
}
