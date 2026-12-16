/**
 *
 * 支持：QR 版本 1–10、纠错等级 M（与电脑端 PSQr 生成参数一致）、Byte / Alphanumeric / Numeric 模式；
 * 输入：相机 NV21 预览帧的 Y 平面（或测试用灰度矩阵）；输出：二维码文本或 null。
 *
 * 算法：Otsu 阈值二值化 → 1:1:3:1:1 寻象图形扫描 + 十字校验 → 三点仿射采样网格 →
 * 格式信息 BCH 表匹配 → 去掩码读取码字 → 分块去交错 → Reed-Solomon(BM/Chien/Forney) 纠错 →
 * 数据段解析（UTF-8）。纯 Java 无 Android 依赖，可在桌面 JDK 上跑自测。
 */
package com.photosorter.mobile;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

public final class QrDecoder {
    private QrDecoder() {}

    // 版本 1-10，纠错等级 M 的分块表：{总码字数, 每块EC码字数, 块1数据码字数, 块1块数, 块2数据码字数, 块2块数}
    private static final int[][] BLOCKS_M = {
            null,
            {26, 10, 16, 1, 0, 0},
            {44, 16, 28, 1, 0, 0},
            {70, 26, 44, 1, 0, 0},
            {100, 18, 32, 2, 0, 0},
            {134, 24, 43, 2, 0, 0},
            {172, 16, 27, 4, 0, 0},
            {196, 18, 31, 4, 0, 0},
            {242, 22, 38, 2, 39, 2},
            {292, 22, 36, 3, 37, 2},
            {346, 26, 43, 4, 44, 1},
    };
    private static final int[][] ALIGN_CENTERS = {
            null, {}, {6, 18}, {6, 22}, {6, 26}, {6, 30}, {6, 34},
            {6, 22, 38}, {6, 24, 42}, {6, 26, 46}, {6, 28, 50},
    };
    private static final String ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:";

    // ------------------------------------------------------------------ 公共入口
    /** 解码相机 NV21 预览帧的 Y 平面。 */
    public static String decodeYPlane(byte[] yPlane, int width, int height) {
        if (yPlane == null || width < 21 || height < 21 || yPlane.length < width * height) return null;
        int n = width * height;
        int[] hist = new int[256];
        for (int i = 0; i < n; i++) hist[yPlane[i] & 0xFF]++;
        int threshold = otsu(hist, n);
        boolean[][] black = new boolean[height][width];
        for (int y = 0; y < height; y++) {
            int row = y * width;
            for (int x = 0; x < width; x++) {
                black[y][x] = (yPlane[row + x] & 0xFF) < threshold;
            }
        }
        String text = decodeMatrixImage(black);
        if (text != null) return text;
        // 兜底：简单 128 阈值（过曝/反光屏幕时 Otsu 可能偏斜）
        for (int y = 0; y < height; y++) {
            int row = y * width;
            for (int x = 0; x < width; x++) {
                black[y][x] = (yPlane[row + x] & 0xFF) < 128;
            }
        }
        return decodeMatrixImage(black);
    }

    /** 测试入口：直接传模块矩阵（true=黑），非法尺寸返回 null。 */
    public static String decodeModuleMatrix(boolean[][] matrix) {
        if (matrix == null) return null;
        int dim = matrix.length;
        if (dim < 21 || dim > 57 || (dim - 17) % 4 != 0) return null;
        return decodeSampled(matrix);
    }

    private static int otsu(int[] hist, int total) {
        long sum = 0;
        for (int i = 0; i < 256; i++) sum += (long) i * hist[i];
        long sumB = 0;
        int wB = 0;
        double bestVar = -1;
        int threshold = 128;
        for (int t = 0; t < 256; t++) {
            wB += hist[t];
            if (wB == 0) continue;
            int wF = total - wB;
            if (wF == 0) break;
            sumB += (long) t * hist[t];
            double mB = (double) sumB / wB;
            double mF = (double) (sum - sumB) / wF;
            double var = (double) wB * wF * (mB - mF) * (mB - mF);
            if (var > bestVar) {
                bestVar = var;
                threshold = t + 1;
            }
        }
        if (threshold < 20) threshold = 20;
        if (threshold > 235) threshold = 235;
        return threshold;
    }

    // ------------------------------------------------------------------ 寻象图形定位
    private static final class Finder {
        double x;
        double y;
        double module;
        int hits;

        Finder(double x, double y, double module) {
            this.x = x;
            this.y = y;
            this.module = module;
            this.hits = 1;
        }
    }

    private static String decodeMatrixImage(boolean[][] black) {
        int h = black.length;
        int w = black[0].length;
        List<Finder> finders = findFinders(black, w, h);
        if (finders.size() < 3) return null;
        finders.sort((a, b) -> Integer.compare(b.hits, a.hits));
        if (finders.size() > 12) finders = new ArrayList<>(finders.subList(0, 12));
        final List<Finder> fList = finders;
        List<int[]> combos = new ArrayList<>();
        int m = fList.size();
        for (int i = 0; i < m - 2; i++) {
            for (int j = i + 1; j < m - 1; j++) {
                for (int k = j + 1; k < m; k++) {
                    combos.add(new int[]{i, j, k});
                }
            }
        }
        combos.sort((a, b) -> Double.compare(
                triArea(fList.get(b[0]), fList.get(b[1]), fList.get(b[2])),
                triArea(fList.get(a[0]), fList.get(a[1]), fList.get(a[2]))));
        for (int[] idx : combos) {
            Finder a = fList.get(idx[0]);
            Finder b = fList.get(idx[1]);
            Finder c = fList.get(idx[2]);
            String result = tryTriple(black, a, b, c, false);
            if (result != null) return result;
            result = tryTriple(black, a, b, c, true);
            if (result != null) return result;
        }
        return null;
    }

    private static double triArea(Finder a, Finder b, Finder c) {
        return Math.abs((b.x - a.x) * (c.y - a.y) - (c.x - a.x) * (b.y - a.y)) / 2.0;
    }

    private static String tryTriple(boolean[][] black, Finder f1, Finder f2, Finder f3, boolean swapLegs) {
        double d12 = dist(f1, f2);
        double d13 = dist(f1, f3);
        double d23 = dist(f2, f3);
        Finder tl, a, b;
        double r1 = Math.abs(d12 * d12 + d13 * d13 - d23 * d23);
        double r2 = Math.abs(d12 * d12 + d23 * d23 - d13 * d13);
        double r3 = Math.abs(d13 * d13 + d23 * d23 - d12 * d12);
        if (r1 <= r2 && r1 <= r3) {
            tl = f1; a = f2; b = f3;
        } else if (r2 <= r3) {
            tl = f2; a = f1; b = f3;
        } else {
            tl = f3; a = f1; b = f2;
        }
        double legA = dist(tl, a);
        double legB = dist(tl, b);
        if (legA < 10 || legB < 10) return null;
        double ratio = Math.max(legA, legB) / Math.min(legA, legB);
        if (ratio > 1.45) return null;
        Finder tr = a, bl = b;
        double cross = (tr.x - tl.x) * (bl.y - tl.y) - (bl.x - tl.x) * (tr.y - tl.y);
        if (cross < 0) { Finder t = tr; tr = bl; bl = t; }
        if (swapLegs) { Finder t = tr; tr = bl; bl = t; }
        double module = (tl.module + tr.module + bl.module) / 3.0;
        if (module < 1.0) return null;
        double span = (legA + legB) / 2.0;
        int version = (int) Math.round(((span / module) - 10.0) / 4.0);
        if (version < 1) version = 1;
        if (version > 10) version = 10;
        int dim = 21 + 4 * (version - 1);
        // 用采样后的单元尺寸反推单位向量（比单个 finder 宽度更准）
        double unitX = (tr.x - tl.x) / (dim - 7);
        double unitY = (tr.y - tl.y) / (dim - 7);
        double unitX2 = (bl.x - tl.x) / (dim - 7);
        double unitY2 = (bl.y - tl.y) / (dim - 7);
        double modEst = (len(unitX, unitY) + len(unitX2, unitY2)) / 2.0;
        if (modEst < 0.8 || modEst > 500) return null;
        boolean[][] mat = new boolean[dim][dim];
        for (int r = 0; r < dim; r++) {
            for (int c = 0; c < dim; c++) {
                double u = (c + 0.5) - 3.5;
                double v = (r + 0.5) - 3.5;
                double px = tl.x + u * unitX + v * unitX2;
                double py = tl.y + u * unitY + v * unitY2;
                mat[r][c] = sample(black, px, py, modEst);
            }
        }
        return decodeSampled(mat);
    }

    private static double len(double x, double y) {
        return Math.sqrt(x * x + y * y);
    }

    private static double dist(Finder a, Finder b) {
        return len(a.x - b.x, a.y - b.y);
    }

    private static boolean sample(boolean[][] black, double px, double py, double module) {
        int h = black.length;
        int w = black[0].length;
        if (module >= 3.0) {
            int votes = 0;
            int total = 0;
            double d = Math.max(0.7, module * 0.22);
            double[][] offs = {{0, 0}, {-d, 0}, {d, 0}, {0, -d}, {0, d}};
            for (double[] off : offs) {
                int x = (int) Math.round(px + off[0]);
                int y = (int) Math.round(py + off[1]);
                if (x < 0 || y < 0 || x >= w || y >= h) continue;
                total++;
                if (black[y][x]) votes++;
            }
            return total > 0 && votes * 2 >= total;
        }
        int x = (int) Math.round(px);
        int y = (int) Math.round(py);
        if (x < 0 || y < 0 || x >= w || y >= h) return false;
        return black[y][x];
    }

    private static List<Finder> findFinders(boolean[][] black, int w, int h) {
        List<Finder> found = new ArrayList<>();
        for (int y = 0; y < h; y++) {
            List<int[]> runs = new ArrayList<>(); // {isBlack, start, len}
            int i = 0;
            while (i < w) {
                boolean color = black[y][i];
                int j = i + 1;
                while (j < w && black[y][j] == color) j++;
                runs.add(new int[]{color ? 1 : 0, i, j - i});
                i = j;
            }
            for (int r = 0; r + 4 < runs.size(); r++) {
                if (runs.get(r)[0] != 1) continue;
                if (runs.get(r + 1)[0] != 0 || runs.get(r + 2)[0] != 1
                        || runs.get(r + 3)[0] != 0 || runs.get(r + 4)[0] != 1) continue;
                int[] lens = {
                        runs.get(r)[2], runs.get(r + 1)[2], runs.get(r + 2)[2],
                        runs.get(r + 3)[2], runs.get(r + 4)[2]
                };
                if (!ratioMatch(lens)) continue;
                double centerX = runs.get(r + 2)[1] + runs.get(r + 2)[2] / 2.0;
                double module = (lens[0] + lens[1] + lens[2] + lens[3] + lens[4]) / 7.0;
                double[] cy = crossCheckVertical(black, centerX, y, w, h);
                if (cy == null) continue;
                double centerY = cy[0];
                double moduleV = cy[1];
                double[] cx = crossCheckHorizontal(black, centerX, centerY, w, h);
                if (cx == null) continue;
                addFinder(found, cx[0], centerY, (module + moduleV + cx[1]) / 3.0);
            }
        }
        return found;
    }

    private static boolean ratioMatch(int[] lens) {
        int total = lens[0] + lens[1] + lens[2] + lens[3] + lens[4];
        if (total < 7) return false;
        double module = total / 7.0;
        double tol = module * 0.62;
        if (Math.abs(lens[0] - module) > tol) return false;
        if (Math.abs(lens[1] - module) > tol) return false;
        if (Math.abs(lens[2] - 3 * module) > module * 1.25) return false;
        if (Math.abs(lens[3] - module) > tol) return false;
        if (Math.abs(lens[4] - module) > tol) return false;
        return true;
    }

    private static double[] crossCheckVertical(boolean[][] black, double cx, int y, int w, int h) {
        int x = (int) Math.round(cx);
        if (x < 0 || x >= w || y < 0 || y >= h || !black[y][x]) return null;
        int topBlack = y;
        while (topBlack >= 0 && black[topBlack][x]) topBlack--;
        topBlack++;
        int botBlack = y;
        while (botBlack < h && black[botBlack][x]) botBlack++;
        botBlack--;
        int[] counts = new int[5];
        counts[2] = botBlack - topBlack + 1;
        int yy = topBlack - 1;
        while (yy >= 0 && !black[yy][x]) { counts[1]++; yy--; }
        while (yy >= 0 && black[yy][x]) { counts[0]++; yy--; }
        yy = botBlack + 1;
        while (yy < h && !black[yy][x]) { counts[3]++; yy++; }
        while (yy < h && black[yy][x]) { counts[4]++; yy++; }
        if (counts[0] == 0 || counts[1] == 0 || counts[2] == 0 || counts[3] == 0 || counts[4] == 0) return null;
        if (!ratioMatch(counts)) return null;
        int total = counts[0] + counts[1] + counts[2] + counts[3] + counts[4];
        return new double[]{(topBlack + botBlack) / 2.0, total / 7.0};
    }

    private static double[] crossCheckHorizontal(boolean[][] black, double cx, double cy, int w, int h) {
        int y = (int) Math.round(cy);
        int x = (int) Math.round(cx);
        if (y < 0 || y >= h || x < 0 || x >= w || !black[y][x]) return null;
        int leftBlack = x;
        while (leftBlack >= 0 && black[y][leftBlack]) leftBlack--;
        leftBlack++;
        int rightBlack = x;
        while (rightBlack < w && black[y][rightBlack]) rightBlack++;
        rightBlack--;
        int[] counts = new int[5];
        counts[2] = rightBlack - leftBlack + 1;
        int xx = leftBlack - 1;
        while (xx >= 0 && !black[y][xx]) { counts[1]++; xx--; }
        while (xx >= 0 && black[y][xx]) { counts[0]++; xx--; }
        xx = rightBlack + 1;
        while (xx < w && !black[y][xx]) { counts[3]++; xx++; }
        while (xx < w && black[y][xx]) { counts[4]++; xx++; }
        if (counts[0] == 0 || counts[1] == 0 || counts[2] == 0 || counts[3] == 0 || counts[4] == 0) return null;
        if (!ratioMatch(counts)) return null;
        int total = counts[0] + counts[1] + counts[2] + counts[3] + counts[4];
        return new double[]{(leftBlack + rightBlack) / 2.0, total / 7.0};
    }

    private static void addFinder(List<Finder> found, double x, double y, double module) {
        for (Finder f : found) {
            double d = len(f.x - x, f.y - y);
            if (d <= Math.max(6.0, module * 2.5)) {
                f.x = (f.x * f.hits + x) / (f.hits + 1);
                f.y = (f.y * f.hits + y) / (f.hits + 1);
                f.module = (f.module * f.hits + module) / (f.hits + 1);
                f.hits++;
                return;
            }
        }
        found.add(new Finder(x, y, module));
    }

    // ------------------------------------------------------------------ 矩阵解码
    private static String decodeSampled(boolean[][] mat) {
        int dim = mat.length;
        int version = (dim - 17) / 4;
        if (version < 1 || version > 10) return null;
        int[] fmt = readFormat(mat);
        if (fmt == null) return null;
        int ecBits = (fmt[0] >> 3) & 3;
        int mask = fmt[0] & 7;
        if (ecBits != 0) return null; // 仅纠错等级 M（电脑端 PSQr 固定 M）
        int[] info = BLOCKS_M[version];
        int totalCodewords = info[0];
        int ecPerBlock = info[1];
        int numBlocks = info[3] + info[5];
        int[] raw = new int[totalCodewords];
        int bitIndex = 0;
        int totalBits = totalCodewords * 8;
        boolean up = true;
        for (int right = dim - 1; right >= 1; right -= 2) {
            if (right == 6) right = 5;
            for (int step = 0; step < dim; step++) {
                int row = up ? dim - 1 - step : step;
                for (int j = 0; j < 2; j++) {
                    int col = right - j;
                    if (isFunction(row, col, dim, version)) continue;
                    if (bitIndex >= totalBits) break;
                    boolean bit = mat[row][col];
                    if (maskBit(mask, row, col)) bit = !bit;
                    if (bit) raw[bitIndex >> 3] |= 1 << (7 - (bitIndex & 7));
                    bitIndex++;
                }
            }
            up = !up;
        }
        if (bitIndex < totalBits) return null;
        int[] dataLens = new int[numBlocks];
        int[][] blocks = new int[numBlocks][];
        int bIdx = 0;
        for (int i = 0; i < info[3]; i++) dataLens[bIdx++] = info[2];
        for (int i = 0; i < info[5]; i++) dataLens[bIdx++] = info[4];
        for (int i = 0; i < numBlocks; i++) blocks[i] = new int[dataLens[i] + ecPerBlock];
        int maxDataLen = Math.max(info[3] > 0 ? info[2] : 0, info[5] > 0 ? info[4] : 0);
        int idx = 0;
        for (int i = 0; i < maxDataLen; i++) {
            for (int b = 0; b < numBlocks; b++) {
                if (i < dataLens[b]) blocks[b][i] = raw[idx++];
            }
        }
        for (int i = 0; i < ecPerBlock; i++) {
            for (int b = 0; b < numBlocks; b++) {
                blocks[b][dataLens[b] + i] = raw[idx++];
            }
        }
        int totalData = 0;
        for (int len : dataLens) totalData += len;
        byte[] data = new byte[totalData];
        int dataPos = 0;
        for (int b = 0; b < numBlocks; b++) {
            int[] corrected = rsCorrect(blocks[b], ecPerBlock);
            if (corrected == null) return null;
            for (int i = 0; i < dataLens[b]; i++) data[dataPos++] = (byte) corrected[i];
        }
        return parseSegments(data, totalData, version);
    }

    private static boolean maskBit(int mask, int r, int c) {
        switch (mask) {
            case 0: return (r + c) % 2 == 0;
            case 1: return r % 2 == 0;
            case 2: return c % 3 == 0;
            case 3: return (r + c) % 3 == 0;
            case 4: return (r / 2 + c / 3) % 2 == 0;
            case 5: return (r * c) % 2 + (r * c) % 3 == 0;
            case 6: return ((r * c) % 2 + (r * c) % 3) % 2 == 0;
            case 7: return ((r + c) % 2 + (r * c) % 3) % 2 == 0;
            default: return false;
        }
    }

    private static boolean isFunction(int r, int c, int dim, int version) {
        if (r <= 8 && c <= 8) return true;
        if (r <= 8 && c >= dim - 8) return true;
        if (r >= dim - 8 && c <= 8) return true;
        if (r == 6 || c == 6) return true;
        if (version >= 7) {
            if (r >= dim - 11 && r <= dim - 9 && c <= 5) return true;
            if (c >= dim - 11 && c <= dim - 9 && r <= 5) return true;
        }
        if (version >= 2) {
            int[] centers = ALIGN_CENTERS[version];
            for (int cr : centers) {
                for (int cc : centers) {
                    if ((cr == 6 && cc == 6) || (cr == 6 && cc == dim - 7)
                            || (cr == dim - 7 && cc == 6)) continue;
                    if (Math.abs(r - cr) <= 2 && Math.abs(c - cc) <= 2) return true;
                }
            }
        }
        return false;
    }

    private static int[] readFormat(boolean[][] mat) {
        int dim = mat.length;
        int bits1 = 0;
        int[][] seq1 = {
                {8, 0}, {8, 1}, {8, 2}, {8, 3}, {8, 4}, {8, 5}, {8, 7}, {8, 8},
                {7, 8}, {5, 8}, {4, 8}, {3, 8}, {2, 8}, {1, 8}, {0, 8}
        };
        for (int[] p : seq1) {
            bits1 = (bits1 << 1) | (mat[p[0]][p[1]] ? 1 : 0);
        }
        int bits2 = 0;
        for (int r = dim - 1; r >= dim - 7; r--) {
            bits2 = (bits2 << 1) | (mat[r][8] ? 1 : 0);
        }
        for (int c = dim - 8; c < dim; c++) {
            bits2 = (bits2 << 1) | (mat[8][c] ? 1 : 0);
        }
        int[] best = null;
        int bestDist = 99;
        for (int data = 0; data < 32; data++) {
            int word = formatCodeword(data);
            int d1 = Integer.bitCount(word ^ bits1);
            int d2 = Integer.bitCount(word ^ bits2);
            int d = Math.min(d1, d2);
            if (d < bestDist) {
                bestDist = d;
                best = new int[]{data};
            }
        }
        if (best == null || bestDist > 3) return null;
        return best;
    }

    private static int formatCodeword(int data) {
        int rem = data;
        for (int i = 0; i < 10; i++) {
            rem = (rem << 1) ^ ((rem >>> 9) * 0x537);
        }
        return ((data << 10) | (rem & 0x3FF)) ^ 0x5412;
    }

    // ------------------------------------------------------------------ 数据段解析
    private static final class BitReader {
        final byte[] data;
        final int totalBytes;
        int bitPos;

        BitReader(byte[] data, int totalBytes) {
            this.data = data;
            this.totalBytes = totalBytes;
            this.bitPos = 0;
        }

        int available() {
            return totalBytes * 8 - bitPos;
        }

        int read(int n) {
            int v = 0;
            for (int i = 0; i < n; i++) {
                int bytePos = bitPos >> 3;
                int bit = (data[bytePos] >> (7 - (bitPos & 7))) & 1;
                v = (v << 1) | bit;
                bitPos++;
            }
            return v;
        }
    }

    private static String parseSegments(byte[] data, int len, int version) {
        BitReader br = new BitReader(data, len);
        StringBuilder out = new StringBuilder();
        while (br.available() >= 4) {
            int mode = br.read(4);
            if (mode == 0) break;
            if (mode == 7) {
                if (br.available() < 8) return null;
                int first = br.read(8);
                if ((first & 0x80) != 0) {
                    if ((first & 0xC0) == 0x80) {
                        if (br.available() < 8) return null;
                        br.read(8);
                    } else if ((first & 0xE0) == 0xC0) {
                        if (br.available() < 16) return null;
                        br.read(16);
                    }
                }
                continue;
            }
            if (mode == 1) {
                int countBits = version <= 9 ? 10 : 12;
                if (br.available() < countBits) return null;
                int count = br.read(countBits);
                while (count >= 3) {
                    if (br.available() < 10) return null;
                    int v = br.read(10);
                    out.append((char) ('0' + v / 100));
                    out.append((char) ('0' + (v / 10) % 10));
                    out.append((char) ('0' + v % 10));
                    count -= 3;
                }
                if (count == 2) {
                    if (br.available() < 7) return null;
                    int v = br.read(7);
                    out.append((char) ('0' + v / 10));
                    out.append((char) ('0' + v % 10));
                } else if (count == 1) {
                    if (br.available() < 4) return null;
                    out.append((char) ('0' + br.read(4)));
                }
            } else if (mode == 2) {
                int countBits = version <= 9 ? 9 : 11;
                if (br.available() < countBits) return null;
                int count = br.read(countBits);
                while (count >= 2) {
                    if (br.available() < 11) return null;
                    int v = br.read(11);
                    if (v / 45 >= ALNUM.length() || v % 45 >= ALNUM.length()) return null;
                    out.append(ALNUM.charAt(v / 45));
                    out.append(ALNUM.charAt(v % 45));
                    count -= 2;
                }
                if (count == 1) {
                    if (br.available() < 6) return null;
                    int v = br.read(6);
                    if (v >= ALNUM.length()) return null;
                    out.append(ALNUM.charAt(v));
                }
            } else if (mode == 4) {
                int countBits = version <= 9 ? 8 : 16;
                if (br.available() < countBits) return null;
                int count = br.read(countBits);
                if (br.available() < count * 8) return null;
                byte[] bytes = new byte[count];
                for (int i = 0; i < count; i++) bytes[i] = (byte) br.read(8);
                out.append(new String(bytes, StandardCharsets.UTF_8));
            } else {
                return null;
            }
        }
        return out.toString();
    }

    // ------------------------------------------------------------------ Reed-Solomon
    private static final int[] GF_EXP = new int[512];
    private static final int[] GF_LOG = new int[256];

    static {
        int x = 1;
        for (int i = 0; i < 255; i++) {
            GF_EXP[i] = x;
            GF_LOG[x] = i;
            x <<= 1;
            if (x >= 256) x ^= 0x11D;
        }
        for (int i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255];
    }

    private static int gfMul(int a, int b) {
        if (a == 0 || b == 0) return 0;
        return GF_EXP[GF_LOG[a] + GF_LOG[b]];
    }

    private static int gfInv(int a) {
        if (a == 0) return 0;
        return GF_EXP[255 - GF_LOG[a]];
    }

    private static int gfDiv(int a, int b) {
        if (a == 0 || b == 0) return 0;
        int idx = (GF_LOG[a] - GF_LOG[b] + 255) % 255;
        return GF_EXP[idx];
    }

    private static int[] rsCorrect(int[] codewords, int ecCount) {
        int n = codewords.length;
        int[] synd = new int[ecCount];
        boolean clean = true;
        for (int i = 0; i < ecCount; i++) {
            int s = 0;
            int alpha = GF_EXP[i];
            for (int c : codewords) s = gfMul(s, alpha) ^ c;
            synd[i] = s;
            if (s != 0) clean = false;
        }
        if (clean) return codewords.clone();
        int[] C = new int[n + 2];
        int[] B = new int[n + 2];
        C[0] = 1;
        B[0] = 1;
        int L = 0;
        int m = 1;
        int b = 1;
        for (int step = 0; step < ecCount; step++) {
            int d = synd[step];
            for (int i = 1; i <= L; i++) d ^= gfMul(C[i], synd[step - i]);
            if (d == 0) {
                m++;
            } else {
                int[] T = C.clone();
                int coef = gfDiv(d, b);
                for (int j = 0; j + m < C.length; j++) {
                    if (B[j] != 0) C[j + m] ^= gfMul(coef, B[j]);
                }
                if (2 * L <= step) {
                    L = step + 1 - L;
                    B = T;
                    b = d;
                    m = 1;
                } else {
                    m++;
                }
            }
        }
        if (L == 0 || L > ecCount / 2) return null;
        int[] errPos = new int[L];
        int found = 0;
        for (int k = 0; k < n; k++) {
            int exponent = n - 1 - k;
            int xInv = GF_EXP[(255 - (exponent % 255)) % 255];
            int val = 0;
            int pow = 1;
            for (int i = 0; i <= L; i++) {
                val ^= gfMul(C[i], pow);
                pow = gfMul(pow, xInv);
            }
            if (val == 0) {
                if (found >= L) return null;
                errPos[found++] = k;
            }
        }
        if (found != L) return null;
        int[] omega = new int[ecCount];
        for (int i = 0; i < ecCount; i++) {
            int v = 0;
            for (int j = 0; j <= i && j <= L; j++) v ^= gfMul(C[j], synd[i - j]);
            omega[i] = v;
        }
        int[] result = codewords.clone();
        for (int idx = 0; idx < found; idx++) {
            int k = errPos[idx];
            int exponent = n - 1 - k;
            int X = GF_EXP[exponent % 255];
            int xInv = gfInv(X);
            int num = 0;
            int pow = 1;
            for (int i = 0; i < ecCount; i++) {
                num ^= gfMul(omega[i], pow);
                pow = gfMul(pow, xInv);
            }
            int den = 0;
            int p = 1;
            int xInv2 = gfMul(xInv, xInv);
            for (int i = 1; i <= L; i += 2) {
                den ^= gfMul(C[i], p);
                p = gfMul(p, xInv2);
            }
            if (den == 0) return null;
            int magnitude = gfDiv(gfMul(X, num), den);
            result[k] ^= magnitude;
        }
        for (int i = 0; i < ecCount; i++) {
            int s = 0;
            int alpha = GF_EXP[i];
            for (int c : result) s = gfMul(s, alpha) ^ c;
            if (s != 0) return null;
        }
        return result;
    }
}
