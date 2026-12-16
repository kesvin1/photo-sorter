/**
 * 用法：java com.photosorter.mobile.QrDecoderSelfTest <matrix|pgm> <input-file> <expected-utf8-file>
 */
package com.photosorter.mobile;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.Paths;
import java.util.Arrays;
import java.util.List;

public final class QrDecoderSelfTest {
    public static void main(String[] args) throws Exception {
        if (args.length < 3) {
            System.out.println("usage: <matrix|pgm> <input> <expected-file>");
            System.exit(2);
        }
        String mode = args[0];
        Path input = Paths.get(args[1]);
        String expected = new String(Files.readAllBytes(Paths.get(args[2])), StandardCharsets.UTF_8);
        String got = null;
        if ("matrix".equals(mode)) {
            List<String> lines = Files.readAllLines(input, StandardCharsets.UTF_8);
            int dim = Integer.parseInt(lines.get(0).trim());
            boolean[][] mat = new boolean[dim][dim];
            for (int r = 0; r < dim; r++) {
                String row = lines.get(r + 1).trim();
                for (int c = 0; c < dim; c++) mat[r][c] = row.charAt(c) == '1';
            }
            got = QrDecoder.decodeModuleMatrix(mat);
        } else if ("pgm".equals(mode)) {
            byte[] all = Files.readAllBytes(input);
            int idx = 0;
            int nl = 0;
            StringBuilder hdr = new StringBuilder();
            while (idx < all.length && nl < 3) {
                char ch = (char) all[idx++];
                hdr.append(ch);
                if (ch == '\n') nl++;
            }
            String[] parts = hdr.toString().trim().split("\\s+");
            int w = Integer.parseInt(parts[1]);
            int h = Integer.parseInt(parts[2]);
            byte[] y = Arrays.copyOfRange(all, idx, all.length);
            got = QrDecoder.decodeYPlane(y, w, h);
        } else {
            System.out.println("unknown mode");
            System.exit(2);
        }
        if (expected.equals(got)) {
            System.out.println("OK len=" + expected.length());
            System.exit(0);
        }
        System.out.println("FAIL got=" + (got == null ? "null" : got));
        System.exit(1);
    }
}
