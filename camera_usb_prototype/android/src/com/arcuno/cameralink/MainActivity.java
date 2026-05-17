package com.arcuno.cameralink;

import android.Manifest;
import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.hardware.camera2.CameraAccessException;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureFailure;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.TotalCaptureResult;
import android.hardware.camera2.params.OutputConfiguration;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.util.Log;
import android.util.Range;
import android.util.Size;
import android.view.Gravity;
import android.view.Surface;
import android.view.Window;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.BufferedOutputStream;
import java.io.Closeable;
import java.io.DataOutputStream;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.Comparator;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

public final class MainActivity extends Activity {
    private static final String TAG = "ArcunoCameraLink";
    private static final int CAMERA_PERMISSION_REQUEST = 4310;
    private static final String HOST = "127.0.0.1";
    private static final int DEFAULT_PORT = 27183;
    private static final int DEFAULT_JPEG_QUALITY = 88;
    private static final String DEFAULT_CAMERA_MODE = "ultrawide";
    private static final int SEND_QUEUE_CAPACITY = 1;
    private static final byte[] MAGIC = new byte[]{'A', 'R', 'C', '1'};

    private final Handler mainHandler = new Handler(Looper.getMainLooper());
    private final ArrayBlockingQueue<Frame> sendQueue =
            new ArrayBlockingQueue<Frame>(SEND_QUEUE_CAPACITY);
    private final AtomicLong framesCaptured = new AtomicLong();
    private final AtomicLong framesSent = new AtomicLong();
    private final AtomicLong framesDropped = new AtomicLong();
    private final AtomicLong bytesSent = new AtomicLong();
    private final AtomicLong sendFailures = new AtomicLong();

    private CameraManager cameraManager;
    private CameraDevice cameraDevice;
    private CameraCaptureSession captureSession;
    private ImageReader jpegReader;
    private ImageReader previewReader;
    private HandlerThread cameraThread;
    private Handler cameraHandler;
    private Thread senderThread;
    private PowerManager.WakeLock wakeLock;

    private TextView titleText;
    private TextView statusText;
    private TextView statsText;
    private TextView configText;
    private Button startButton;
    private Button stopButton;

    private volatile boolean running;
    private volatile String cameraStatus = "idle";
    private volatile String linkStatus = "idle";
    private volatile long lastUiRefreshMs;

    private String cameraId;
    private String physicalCameraId;
    private String cameraMode = DEFAULT_CAMERA_MODE;
    private String cameraLabel = "selecting";
    private Size jpegSize;
    private Size previewSize;
    private Range<Integer> targetFpsRange;
    private int sensorOrientation;
    private int port = DEFAULT_PORT;
    private int jpegQuality = DEFAULT_JPEG_QUALITY;
    private int afMode = CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE;
    private long startedAtMs;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        requestWindowFeature(Window.FEATURE_NO_TITLE);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);

        cameraManager = (CameraManager) getSystemService(Context.CAMERA_SERVICE);
        buildUi();
        updateConfigText();

        if (hasCameraPermission()) {
            startAll();
        } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA_PERMISSION_REQUEST);
        }
    }

    @Override
    protected void onDestroy() {
        stopAll();
        super.onDestroy();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (running) {
            stopAll();
            startAll();
        }
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == CAMERA_PERMISSION_REQUEST
                && grantResults.length > 0
                && grantResults[0] == PackageManager.PERMISSION_GRANTED) {
            startAll();
        } else {
            cameraStatus = "camera permission denied";
            refreshUiNow();
        }
    }

    private void buildUi() {
        ScrollView scrollView = new ScrollView(this);
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(18), dp(18), dp(18), dp(18));
        root.setBackgroundColor(Color.rgb(248, 249, 250));
        scrollView.addView(root);

        titleText = new TextView(this);
        titleText.setText("Arcuno Camera Link");
        titleText.setTextColor(Color.rgb(20, 24, 28));
        titleText.setTextSize(24);
        titleText.setGravity(Gravity.START);
        root.addView(titleText, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));

        configText = makeText(14, Color.rgb(55, 63, 71));
        configText.setPadding(0, dp(12), 0, dp(12));
        root.addView(configText);

        statusText = makeText(16, Color.rgb(20, 24, 28));
        statusText.setPadding(0, dp(8), 0, dp(8));
        root.addView(statusText);

        statsText = makeText(15, Color.rgb(55, 63, 71));
        statsText.setPadding(0, dp(8), 0, dp(16));
        root.addView(statsText);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.START);
        root.addView(row);

        startButton = new Button(this);
        startButton.setText("Start");
        startButton.setOnClickListener(v -> startAll());
        row.addView(startButton, new LinearLayout.LayoutParams(0, dp(48), 1));

        stopButton = new Button(this);
        stopButton.setText("Stop");
        stopButton.setOnClickListener(v -> stopAll());
        LinearLayout.LayoutParams stopParams = new LinearLayout.LayoutParams(0, dp(48), 1);
        stopParams.setMargins(dp(12), 0, 0, 0);
        row.addView(stopButton, stopParams);

        setContentView(scrollView);
        refreshUiNow();
    }

    private TextView makeText(int sp, int color) {
        TextView textView = new TextView(this);
        textView.setTextSize(sp);
        textView.setTextColor(color);
        textView.setLineSpacing(0, 1.08f);
        return textView;
    }

    private int dp(int value) {
        return (int) (value * getResources().getDisplayMetrics().density + 0.5f);
    }

    private boolean hasCameraPermission() {
        return Build.VERSION.SDK_INT < Build.VERSION_CODES.M
                || checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED;
    }

    private synchronized void startAll() {
        if (running) {
            return;
        }
        if (!hasCameraPermission()) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                requestPermissions(new String[]{Manifest.permission.CAMERA}, CAMERA_PERMISSION_REQUEST);
            }
            return;
        }

        running = true;
        port = clamp(getIntent().getIntExtra("port", DEFAULT_PORT), 1, 65535);
        jpegQuality = clamp(getIntent().getIntExtra("jpeg_quality", DEFAULT_JPEG_QUALITY), 1, 100);
        cameraMode = normalizeCameraMode(getIntent().getStringExtra("camera_mode"));
        Log.i(TAG, "start capture port=" + port
                + " jpegQuality=" + jpegQuality
                + " cameraMode=" + cameraMode);
        startedAtMs = SystemClock.elapsedRealtime();
        framesCaptured.set(0);
        framesSent.set(0);
        framesDropped.set(0);
        bytesSent.set(0);
        sendFailures.set(0);
        sendQueue.clear();
        cameraStatus = "starting";
        linkStatus = "starting";
        refreshUiNow();

        acquireWakeLock();
        startCameraThread();
        startSenderThread();
        openCamera();
    }

    private synchronized void stopAll() {
        if (!running && cameraDevice == null && senderThread == null) {
            return;
        }

        running = false;
        cameraStatus = "stopping";
        linkStatus = "stopping";
        refreshUiNow();

        closeCamera();
        stopCameraThread();
        stopSenderThread();
        releaseWakeLock();

        cameraStatus = "idle";
        linkStatus = "idle";
        refreshUiNow();
    }

    private void acquireWakeLock() {
        try {
            PowerManager powerManager = (PowerManager) getSystemService(Context.POWER_SERVICE);
            if (powerManager != null && wakeLock == null) {
                wakeLock = powerManager.newWakeLock(
                        PowerManager.PARTIAL_WAKE_LOCK,
                        "ArcunoCameraLink:CaptureWakeLock");
                wakeLock.acquire();
            }
        } catch (RuntimeException e) {
            Log.w(TAG, "wake lock unavailable", e);
        }
    }

    private void releaseWakeLock() {
        try {
            if (wakeLock != null && wakeLock.isHeld()) {
                wakeLock.release();
            }
        } catch (RuntimeException e) {
            Log.w(TAG, "wake lock release failed", e);
        } finally {
            wakeLock = null;
        }
    }

    private void startCameraThread() {
        cameraThread = new HandlerThread("ArcunoCamera");
        cameraThread.start();
        cameraHandler = new Handler(cameraThread.getLooper());
    }

    private void stopCameraThread() {
        if (cameraThread != null) {
            cameraThread.quitSafely();
            try {
                cameraThread.join(900);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
            cameraThread = null;
            cameraHandler = null;
        }
    }

    private void openCamera() {
        try {
            CameraChoice choice = chooseBackCamera(cameraMode);
            cameraId = choice.cameraId;
            physicalCameraId = choice.physicalCameraId;
            cameraLabel = choice.cameraLabel;
            jpegSize = choice.jpegSize;
            previewSize = choice.previewSize;
            targetFpsRange = choice.targetFpsRange;
            sensorOrientation = choice.sensorOrientation;
            afMode = choice.afMode;
            updateConfigText();

            cameraStatus = "opening " + cameraLabel;
            refreshUiThrottled();
            cameraManager.openCamera(cameraId, cameraStateCallback, cameraHandler);
        } catch (SecurityException e) {
            cameraStatus = "missing camera permission";
            refreshUiNow();
        } catch (CameraAccessException e) {
            cameraStatus = "camera access failed: " + e.getReason();
            refreshUiNow();
            Log.e(TAG, "open camera failed", e);
        } catch (RuntimeException e) {
            cameraStatus = "camera setup failed: " + e.getMessage();
            refreshUiNow();
            Log.e(TAG, "camera setup failed", e);
        }
    }

    private final CameraDevice.StateCallback cameraStateCallback = new CameraDevice.StateCallback() {
        @Override
        public void onOpened(CameraDevice camera) {
            cameraDevice = camera;
            cameraStatus = "opened";
            refreshUiThrottled();
            createCaptureSession();
        }

        @Override
        public void onDisconnected(CameraDevice camera) {
            cameraStatus = "disconnected";
            refreshUiNow();
            closeQuietly(camera);
        }

        @Override
        public void onError(CameraDevice camera, int error) {
            cameraStatus = "camera error " + error;
            refreshUiNow();
            closeQuietly(camera);
        }
    };

    private void createCaptureSession() {
        if (!running || cameraDevice == null || jpegSize == null) {
            return;
        }
        try {
            jpegReader = ImageReader.newInstance(
                    jpegSize.getWidth(),
                    jpegSize.getHeight(),
                    android.graphics.ImageFormat.JPEG,
                    3);
            jpegReader.setOnImageAvailableListener(jpegImageListener, cameraHandler);

            previewReader = ImageReader.newInstance(
                    previewSize.getWidth(),
                    previewSize.getHeight(),
                    android.graphics.ImageFormat.YUV_420_888,
                    3);
            previewReader.setOnImageAvailableListener(previewImageListener, cameraHandler);

            cameraStatus = "configuring session";
            refreshUiThrottled();
            if (physicalCameraId != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                OutputConfiguration previewOutput =
                        new OutputConfiguration(previewReader.getSurface());
                previewOutput.setPhysicalCameraId(physicalCameraId);
                OutputConfiguration jpegOutput =
                        new OutputConfiguration(jpegReader.getSurface());
                jpegOutput.setPhysicalCameraId(physicalCameraId);
                ArrayList<OutputConfiguration> outputs = new ArrayList<OutputConfiguration>();
                outputs.add(previewOutput);
                outputs.add(jpegOutput);
                cameraDevice.createCaptureSessionByOutputConfigurations(
                        outputs,
                        sessionStateCallback,
                        cameraHandler);
            } else {
                List<Surface> outputs =
                        Arrays.asList(previewReader.getSurface(), jpegReader.getSurface());
                cameraDevice.createCaptureSession(outputs, sessionStateCallback, cameraHandler);
            }
        } catch (CameraAccessException e) {
            cameraStatus = "session failed: " + e.getReason();
            refreshUiNow();
            Log.e(TAG, "create session failed", e);
        }
    }

    private final CameraCaptureSession.StateCallback sessionStateCallback =
            new CameraCaptureSession.StateCallback() {
                @Override
                public void onConfigured(CameraCaptureSession session) {
                    captureSession = session;
                    cameraStatus = "capturing";
                    refreshUiNow();
                    startPreviewRepeating();
                    submitNextCapture();
                }

                @Override
                public void onConfigureFailed(CameraCaptureSession session) {
                    cameraStatus = "session configure failed";
                    refreshUiNow();
                }
            };

    private void startPreviewRepeating() {
        if (!running || cameraDevice == null || captureSession == null || previewReader == null) {
            return;
        }
        try {
            CaptureRequest.Builder builder =
                    cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
            builder.addTarget(previewReader.getSurface());
            configureCommonCaptureSettings(builder);
            builder.set(CaptureRequest.CONTROL_CAPTURE_INTENT,
                    CaptureRequest.CONTROL_CAPTURE_INTENT_PREVIEW);
            captureSession.setRepeatingRequest(builder.build(), null, cameraHandler);
        } catch (CameraAccessException e) {
            Log.w(TAG, "preview repeating failed", e);
        }
    }

    private void submitNextCapture() {
        if (!running || cameraDevice == null || captureSession == null || jpegReader == null) {
            return;
        }
        try {
            CaptureRequest.Builder builder =
                    cameraDevice.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE);
            builder.addTarget(jpegReader.getSurface());
            configureCommonCaptureSettings(builder);
            builder.set(CaptureRequest.CONTROL_CAPTURE_INTENT,
                    CaptureRequest.CONTROL_CAPTURE_INTENT_STILL_CAPTURE);
            builder.set(CaptureRequest.JPEG_QUALITY, (byte) jpegQuality);
            builder.set(CaptureRequest.JPEG_ORIENTATION, getJpegOrientation());
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                builder.set(CaptureRequest.CONTROL_ENABLE_ZSL, false);
            }
            captureSession.capture(builder.build(), captureCallback, cameraHandler);
        } catch (CameraAccessException e) {
            cameraStatus = "capture failed: " + e.getReason();
            refreshUiThrottled();
            retryCaptureSoon();
        } catch (IllegalStateException e) {
            cameraStatus = "capture stopped";
            refreshUiThrottled();
        }
    }

    private void retryCaptureSoon() {
        if (cameraHandler != null && running) {
            cameraHandler.postDelayed(new Runnable() {
                @Override
                public void run() {
                    submitNextCapture();
                }
            }, 100);
        }
    }

    private final CameraCaptureSession.CaptureCallback captureCallback =
            new CameraCaptureSession.CaptureCallback() {
                @Override
                public void onCaptureCompleted(CameraCaptureSession session,
                                               CaptureRequest request,
                                               TotalCaptureResult result) {
                }

                @Override
                public void onCaptureFailed(CameraCaptureSession session,
                                            CaptureRequest request,
                                            CaptureFailure failure) {
                    cameraStatus = "capture failure " + failure.getReason();
                    refreshUiThrottled();
                    retryCaptureSoon();
                }
            };

    private final ImageReader.OnImageAvailableListener jpegImageListener =
            new ImageReader.OnImageAvailableListener() {
                @Override
                public void onImageAvailable(ImageReader reader) {
                    Image image = null;
                    Frame frame = null;
                    boolean queued = false;
                    try {
                        image = reader.acquireNextImage();
                        if (image == null) {
                            return;
                        }
                        ByteBuffer buffer = image.getPlanes()[0].getBuffer();
                        byte[] jpeg = new byte[buffer.remaining()];
                        buffer.get(jpeg);
                        frame = new Frame(
                                framesCaptured.incrementAndGet(),
                                image.getTimestamp(),
                                SystemClock.elapsedRealtimeNanos(),
                                jpegSize.getWidth(),
                                jpegSize.getHeight(),
                                jpeg);
                    } catch (RuntimeException e) {
                        Log.e(TAG, "jpeg read failed", e);
                    } finally {
                        if (image != null) {
                            image.close();
                        }
                    }

                    if (frame != null) {
                        queued = sendQueue.offer(frame);
                        if (!queued) {
                            sendQueue.poll();
                            framesDropped.incrementAndGet();
                            queued = sendQueue.offer(frame);
                        }
                        if (!queued) {
                            framesDropped.incrementAndGet();
                        }
                    }

                    refreshUiThrottled();
                    if (running) {
                        submitNextCapture();
                    }
                }
            };

    private final ImageReader.OnImageAvailableListener previewImageListener =
            new ImageReader.OnImageAvailableListener() {
                @Override
                public void onImageAvailable(ImageReader reader) {
                    Image image = null;
                    try {
                        image = reader.acquireLatestImage();
                    } catch (RuntimeException e) {
                        Log.w(TAG, "preview drain failed", e);
                    } finally {
                        if (image != null) {
                            image.close();
                        }
                    }
                }
            };

    private void configureCommonCaptureSettings(CaptureRequest.Builder builder) {
        builder.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO);
        builder.set(CaptureRequest.CONTROL_AF_MODE, afMode);
        builder.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
        builder.set(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_AUTO);
        if (targetFpsRange != null) {
            builder.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, targetFpsRange);
        }
        builder.set(CaptureRequest.NOISE_REDUCTION_MODE,
                CaptureRequest.NOISE_REDUCTION_MODE_FAST);
        builder.set(CaptureRequest.EDGE_MODE, CaptureRequest.EDGE_MODE_FAST);
    }

    private int getJpegOrientation() {
        int rotation = getWindowManager().getDefaultDisplay().getRotation();
        int deviceDegrees;
        switch (rotation) {
            case Surface.ROTATION_90:
                deviceDegrees = 90;
                break;
            case Surface.ROTATION_180:
                deviceDegrees = 180;
                break;
            case Surface.ROTATION_270:
                deviceDegrees = 270;
                break;
            case Surface.ROTATION_0:
            default:
                deviceDegrees = 0;
                break;
        }
        return (sensorOrientation + deviceDegrees + 360) % 360;
    }

    private CameraChoice chooseBackCamera(String mode) throws CameraAccessException {
        String[] ids = cameraManager.getCameraIdList();
        ArrayList<CameraChoice> choices = new ArrayList<CameraChoice>();
        ArrayList<CameraChoice> physicalChoices = new ArrayList<CameraChoice>();
        for (String id : ids) {
            CameraCharacteristics characteristics = cameraManager.getCameraCharacteristics(id);
            Integer facing = characteristics.get(CameraCharacteristics.LENS_FACING);
            if (facing == null || facing != CameraCharacteristics.LENS_FACING_BACK) {
                continue;
            }

            CameraChoice logicalChoice = buildCameraChoice(
                    id,
                    null,
                    characteristics,
                    "logical back camera " + id);
            if (logicalChoice != null) {
                choices.add(logicalChoice);
            }

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                Set<String> physicalIds = characteristics.getPhysicalCameraIds();
                for (String physicalId : physicalIds) {
                    CameraCharacteristics physicalCharacteristics;
                    try {
                        physicalCharacteristics = cameraManager.getCameraCharacteristics(physicalId);
                    } catch (IllegalArgumentException e) {
                        Log.w(TAG, "cannot inspect physical camera " + physicalId, e);
                        continue;
                    }
                    CameraChoice physicalChoice = buildCameraChoice(
                            id,
                            physicalId,
                            physicalCharacteristics,
                            "physical back camera " + physicalId);
                    if (physicalChoice != null) {
                        physicalChoices.add(physicalChoice);
                    }
                }
            }
        }

        if (mode.equals("ultrawide") && !physicalChoices.isEmpty()) {
            Collections.sort(physicalChoices, new Comparator<CameraChoice>() {
                @Override
                public int compare(CameraChoice a, CameraChoice b) {
                    int focalCompare = Float.compare(a.focalLength, b.focalLength);
                    if (focalCompare != 0) {
                        return focalCompare;
                    }
                    return Long.compare(area(b.jpegSize), area(a.jpegSize));
                }
            });
            CameraChoice choice = physicalChoices.get(0);
            choice.cameraLabel = "ultra-wide physical camera " + choice.physicalCameraId
                    + " via logical " + choice.cameraId;
            Log.i(TAG, "selected " + choice.cameraLabel
                    + " jpeg=" + choice.jpegSize
                    + " focalLength=" + choice.focalLength);
            return choice;
        }

        if (choices.isEmpty()) {
            throw new IllegalStateException("No back camera with JPEG output found");
        }
        Collections.sort(choices, new Comparator<CameraChoice>() {
            @Override
            public int compare(CameraChoice a, CameraChoice b) {
                long aPixels = (long) a.jpegSize.getWidth() * (long) a.jpegSize.getHeight();
                long bPixels = (long) b.jpegSize.getWidth() * (long) b.jpegSize.getHeight();
                return Long.compare(bPixels, aPixels);
            }
        });
        CameraChoice choice = choices.get(0);
        choice.cameraLabel = "main/logical back camera " + choice.cameraId;
        Log.i(TAG, "selected " + choice.cameraLabel
                + " jpeg=" + choice.jpegSize
                + " focalLength=" + choice.focalLength);
        return choice;
    }

    private CameraChoice buildCameraChoice(String logicalCameraId,
                                           String requestedPhysicalCameraId,
                                           CameraCharacteristics characteristics,
                                           String label) {
        StreamConfigurationMap map =
                characteristics.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
        if (map == null) {
            return null;
        }
        Size[] jpegSizes = map.getOutputSizes(android.graphics.ImageFormat.JPEG);
        Size[] previewSizes = map.getOutputSizes(android.graphics.ImageFormat.YUV_420_888);
        if (jpegSizes == null || jpegSizes.length == 0
                || previewSizes == null || previewSizes.length == 0) {
            return null;
        }

        CameraChoice choice = new CameraChoice();
        choice.cameraId = logicalCameraId;
        choice.physicalCameraId = requestedPhysicalCameraId;
        choice.cameraLabel = label;
        choice.jpegSize = chooseLargest(jpegSizes);
        choice.previewSize = choosePreviewSize(previewSizes);
        choice.targetFpsRange = chooseFastestFpsRange(
                characteristics.get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES));
        choice.afMode = chooseBestAfMode(
                characteristics.get(CameraCharacteristics.CONTROL_AF_AVAILABLE_MODES));
        choice.focalLength = chooseShortestFocalLength(
                characteristics.get(CameraCharacteristics.LENS_INFO_AVAILABLE_FOCAL_LENGTHS));
        Integer orientation = characteristics.get(CameraCharacteristics.SENSOR_ORIENTATION);
        choice.sensorOrientation = orientation == null ? 0 : orientation;
        return choice;
    }

    private Size chooseLargest(Size[] sizes) {
        Size best = sizes[0];
        for (Size size : sizes) {
            long current = (long) size.getWidth() * (long) size.getHeight();
            long previous = (long) best.getWidth() * (long) best.getHeight();
            if (current > previous) {
                best = size;
            }
        }
        return best;
    }

    private Size choosePreviewSize(Size[] sizes) {
        Size best = null;
        for (Size size : sizes) {
            if (size.getWidth() >= 640 && size.getHeight() >= 480) {
                if (best == null || area(size) < area(best)) {
                    best = size;
                }
            }
        }
        if (best != null) {
            return best;
        }
        best = sizes[0];
        for (Size size : sizes) {
            if (area(size) < area(best)) {
                best = size;
            }
        }
        return best;
    }

    private long area(Size size) {
        return (long) size.getWidth() * (long) size.getHeight();
    }

    private float chooseShortestFocalLength(float[] focalLengths) {
        if (focalLengths == null || focalLengths.length == 0) {
            return Float.MAX_VALUE;
        }
        float best = focalLengths[0];
        for (float focalLength : focalLengths) {
            if (focalLength > 0.0f && focalLength < best) {
                best = focalLength;
            }
        }
        return best;
    }

    private Range<Integer> chooseFastestFpsRange(Range<Integer>[] ranges) {
        if (ranges == null || ranges.length == 0) {
            return null;
        }
        Range<Integer> best = ranges[0];
        for (Range<Integer> range : ranges) {
            int upperCompare = range.getUpper().compareTo(best.getUpper());
            if (upperCompare > 0
                    || (upperCompare == 0 && range.getLower().compareTo(best.getLower()) > 0)) {
                best = range;
            }
        }
        return best;
    }

    private int chooseBestAfMode(int[] modes) {
        if (contains(modes, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE)) {
            return CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE;
        }
        if (contains(modes, CaptureRequest.CONTROL_AF_MODE_AUTO)) {
            return CaptureRequest.CONTROL_AF_MODE_AUTO;
        }
        return CaptureRequest.CONTROL_AF_MODE_OFF;
    }

    private boolean contains(int[] values, int needle) {
        if (values == null) {
            return false;
        }
        for (int value : values) {
            if (value == needle) {
                return true;
            }
        }
        return false;
    }

    private void closeCamera() {
        try {
            if (captureSession != null) {
                try {
                    captureSession.stopRepeating();
                    captureSession.abortCaptures();
                } catch (CameraAccessException e) {
                    Log.w(TAG, "stop session failed", e);
                } catch (IllegalStateException e) {
                    Log.w(TAG, "session already closed", e);
                }
                closeQuietly(captureSession);
                captureSession = null;
            }
            closeQuietly(cameraDevice);
            cameraDevice = null;
            closeQuietly(jpegReader);
            jpegReader = null;
            closeQuietly(previewReader);
            previewReader = null;
        } catch (RuntimeException e) {
            Log.w(TAG, "close camera failed", e);
        }
    }

    private void startSenderThread() {
        senderThread = new Thread(new Runnable() {
            @Override
            public void run() {
                runSenderLoop();
            }
        }, "ArcunoSocketSender");
        senderThread.start();
    }

    private void stopSenderThread() {
        Thread thread = senderThread;
        senderThread = null;
        if (thread != null) {
            thread.interrupt();
            try {
                thread.join(900);
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
            }
        }
        sendQueue.clear();
    }

    private void runSenderLoop() {
        while (running) {
            Socket socket = null;
            try {
                linkStatus = "connecting to " + HOST + ":" + port;
                refreshUiThrottled();

                socket = new Socket();
                socket.setTcpNoDelay(true);
                socket.setSendBufferSize(256 * 1024);
                socket.connect(new InetSocketAddress(HOST, port), 2000);

                linkStatus = "connected";
                refreshUiThrottled();

                DataOutputStream out = new DataOutputStream(
                        new BufferedOutputStream(socket.getOutputStream(), 64 * 1024));
                while (running && socket.isConnected() && !socket.isClosed()) {
                    Frame frame = sendQueue.poll(250, TimeUnit.MILLISECONDS);
                    if (frame == null) {
                        continue;
                    }
                    writeFrame(out, frame);
                    out.flush();
                    framesSent.incrementAndGet();
                    bytesSent.addAndGet(frame.jpeg.length);
                    refreshUiThrottled();
                }
            } catch (InterruptedException e) {
                Thread.currentThread().interrupt();
                return;
            } catch (IOException e) {
                sendFailures.incrementAndGet();
                linkStatus = "waiting for receiver";
                refreshUiThrottled();
                sleepQuietly(500);
            } finally {
                closeQuietly(socket);
            }
        }
    }

    private void writeFrame(DataOutputStream out, Frame frame) throws IOException {
        out.write(MAGIC);
        out.writeLong(frame.sequence);
        out.writeLong(frame.sensorTimestampNs);
        out.writeLong(frame.appTimestampNs);
        out.writeInt(frame.width);
        out.writeInt(frame.height);
        out.writeInt(frame.jpeg.length);
        out.write(frame.jpeg);
    }

    private void sleepQuietly(long millis) {
        try {
            Thread.sleep(millis);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private void updateConfigText() {
        String config;
        if (cameraId == null || jpegSize == null) {
            config = "socket: " + HOST + ":" + port + "\n"
                    + "camera mode: " + cameraMode + "\n"
                    + "camera: selecting back-camera JPEG stream";
        } else {
            String fps = targetFpsRange == null ? "default" : targetFpsRange.toString();
            config = "socket: " + HOST + ":" + port + "\n"
                    + "camera mode: " + cameraMode + "\n"
                    + "camera: " + cameraLabel + "\n"
                    + "logical id: " + cameraId
                    + (physicalCameraId == null ? "" : "\nphysical id: " + physicalCameraId)
                    + "\n"
                    + "jpeg: " + jpegSize.getWidth() + " x " + jpegSize.getHeight()
                    + " @ quality " + jpegQuality + "\n"
                    + "preview/3A: " + previewSize.getWidth() + " x " + previewSize.getHeight()
                    + "\n"
                    + "AE FPS: " + fps + "\n"
                    + "AF mode: " + afMode;
        }
        final String finalConfig = config;
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                configText.setText(finalConfig);
            }
        });
    }

    private void refreshUiThrottled() {
        long now = SystemClock.elapsedRealtime();
        if (now - lastUiRefreshMs < 250) {
            return;
        }
        lastUiRefreshMs = now;
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                refreshUiNow();
            }
        });
    }

    private void refreshUiNow() {
        if (statusText == null || statsText == null) {
            return;
        }
        long captured = framesCaptured.get();
        long sent = framesSent.get();
        long dropped = framesDropped.get();
        long failures = sendFailures.get();
        long bytes = bytesSent.get();
        double elapsedSeconds = Math.max(0.001,
                (SystemClock.elapsedRealtime() - startedAtMs) / 1000.0);
        double captureFps = captured / elapsedSeconds;
        double sentFps = sent / elapsedSeconds;
        double mbps = (bytes / 1_000_000.0) / elapsedSeconds;

        startButton.setEnabled(!running);
        stopButton.setEnabled(running);
        statusText.setText("camera: " + cameraStatus + "\n"
                + "link: " + linkStatus + "\n"
                + "queue: " + sendQueue.size() + " / " + SEND_QUEUE_CAPACITY);
        statsText.setText(String.format(Locale.US,
                "captured: %d (%.2f fps)\n"
                        + "sent: %d (%.2f fps, %.1f MB/s)\n"
                        + "dropped: %d\n"
                        + "send reconnects/errors: %d",
                captured,
                captureFps,
                sent,
                sentFps,
                mbps,
                dropped,
                failures));
    }

    private void closeQuietly(Closeable closeable) {
        if (closeable == null) {
            return;
        }
        try {
            closeable.close();
        } catch (IOException e) {
            Log.w(TAG, "close failed", e);
        }
    }

    private void closeQuietly(CameraDevice camera) {
        if (camera != null) {
            camera.close();
        }
    }

    private void closeQuietly(CameraCaptureSession session) {
        if (session != null) {
            session.close();
        }
    }

    private void closeQuietly(ImageReader reader) {
        if (reader != null) {
            reader.close();
        }
    }

    private int clamp(int value, int min, int max) {
        return Math.max(min, Math.min(max, value));
    }

    private String normalizeCameraMode(String value) {
        if (value == null) {
            return DEFAULT_CAMERA_MODE;
        }
        String normalized = value.trim().toLowerCase(Locale.US);
        if (normalized.equals("ultrawide") || normalized.equals("ultra-wide")
                || normalized.equals("uw") || normalized.equals("0.5")) {
            return "ultrawide";
        }
        if (normalized.equals("main") || normalized.equals("wide")
                || normalized.equals("logical") || normalized.equals("1x")) {
            return "main";
        }
        return DEFAULT_CAMERA_MODE;
    }

    private static final class Frame {
        final long sequence;
        final long sensorTimestampNs;
        final long appTimestampNs;
        final int width;
        final int height;
        final byte[] jpeg;

        Frame(long sequence,
              long sensorTimestampNs,
              long appTimestampNs,
              int width,
              int height,
              byte[] jpeg) {
            this.sequence = sequence;
            this.sensorTimestampNs = sensorTimestampNs;
            this.appTimestampNs = appTimestampNs;
            this.width = width;
            this.height = height;
            this.jpeg = jpeg;
        }
    }

    private static final class CameraChoice {
        String cameraId;
        String physicalCameraId;
        String cameraLabel;
        Size jpegSize;
        Size previewSize;
        Range<Integer> targetFpsRange;
        int sensorOrientation;
        float focalLength;
        int afMode;
    }
}
