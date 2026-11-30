import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.util.Random;

/**
 * Generates the benchmark test datasets.
 *
 * Usage:  javac TestHelper.java && java TestHelper <set>   (set = 1, 2, 3 or 4)
 *
 * File names, folder layout and file sizes are deterministic (seeded with 1).
 * File contents are random bytes from an unseeded Random, so they are
 * incompressible but not byte-identical between generations.
 *
 * Mapping to the benchmark datasets:
 *   testdata1    = set 1
 *   testdata2    = set 2
 *   testdata3    = set 3
 *   bigfile1     = testData2/BigFile-1.bin (the largest file in set 2)
 *   testdata2_x3 = set 2 three times
 */
public class TestHelper {

    public static void main(String[] args) {
        if(args.length > 0){
            int i = Integer.parseInt(args[0]);
            createTestDataSet(i);
        } else {
            createTestDataSet(2);
        }
    }

    private static void createTestFile(int sizeInMegaBytes, String path) {
        byte[] buffer = new byte[1024 * 1024]; // 1 MB buffer
        Random random = new Random(1);

        try (FileOutputStream out = new FileOutputStream(path, false)) {
            for (int i = 0; i < sizeInMegaBytes; i++) {
                random.nextBytes(buffer);
                out.write(buffer);
            }
        } catch (IOException e) {
            throw new RuntimeException(e);
        }
    }

    public static void createTestDataSet(int set){
        switch (set) {
            case 1:
                writeDataSet1();
                break;
            case 2:
                writeDataSet2();
                break;
            case 3:
                writeDataSet3();
                break;
            case 4:
                writeDataSet4();
                break;
            default:
                throw new IllegalArgumentException("Invalid set value");
        }
    }

    /**
     * Creates a default dataset with 16.7 GBs of data.
     */
    private static void writeDataSet1() {
        Random random = new Random(1);

        String folder = "testData1";
        createTestFileMib(1000, folder + "/BigFile.bin");

        for (int i = 0; i < 100; i++) {
            createTestFileMib(random.nextInt(190) + 10, folder + "/RandomSizeFile-" + i + ".bin");
        }
        for (int i = 0; i < 1000; i++) {
            createTestFileMib(random.nextInt(10) + 1, folder + "/RandomSizeSmallFile-" + i + ".bin");
        }
        for (int i = 0; i < 100; i++) {
            createTestFileMib(random.nextInt(10) + 1, folder + "/someFolder/RandomSizeSmallFile-" + i + ".bin");
        }
    }

    /**
     * Creates a default dataset with 66.7 GBs of data.
     */
    private static void writeDataSet2() {
        Random random = new Random(1);

        String folder = "testData2";
        createTestFileMib(10000, folder + "/BigFile-1.bin");
        createTestFileMib(8000, folder + "/BigFile-2.bin");
        createTestFileMib(6000, folder + "/BigFile-3.bin");
        createTestFileMib(4000, folder + "/BigFile-4.bin");
        createTestFileMib(4000, folder + "/BigFile-5.bin");
        createTestFileMib(4000, folder + "/BigFile-6.bin");

        for (int i = 0; i < 100; i++) {
            createTestFileMib(random.nextInt(450) + 50, folder + "/medium/RandomSizeFile-" + i + ".bin");
        }
        for (int i = 0; i < 1000; i++) {
            createTestFileMib(random.nextInt(10) + 1, folder + "/small/RandomSizeSmallFile-" + i + ".bin");
        }
        for (int i = 0; i < 1000; i++) {
            createTestFileKib(random.nextInt(100) + 1, folder + "/tiny/RandomSizeSmallFile-" + i + ".bin");
        }
    }

    private static void writeDataSet3() {
        Random random = new Random(1);

        String folder = "testData3";

        for (int i = 0; i < 50000; i++) {
            createTestFileKib(random.nextInt(100) + 1, folder + "/RandomSizeSmallFile-" + i + ".bin");
        }
    }

    private static void writeDataSet4() {
        Random random = new Random(1);

        String folder = "testData4";

        createTestFileMib(1024 * 100, folder + "/HugeFile.bin");
    }

    private static void createTestFileMib(int sizeInMegaBytes, String path) {
        createTestFileKib(sizeInMegaBytes * 1024, path);
    }

    private static void createTestFileKib(int sizeInKiloBytes, String path) {
        byte[] buffer = new byte[1024]; // 1 MB buffer
        Random random = new Random();

        File file = new File(path);
        File parentDir = file.getParentFile();
        if (parentDir != null && !parentDir.exists()) {
            boolean mkdirs = parentDir.mkdirs();// create directories if needed
            if(!mkdirs){
                throw new IllegalStateException("Unable to create directory " + parentDir.getAbsolutePath());
            }
        }

        try (FileOutputStream out = new FileOutputStream(file, false)) {
            for (int i = 0; i < sizeInKiloBytes; i++) {
                random.nextBytes(buffer);
                out.write(buffer);
            }
        } catch (IOException e) {
            throw new RuntimeException(e);
        }
    }
}
