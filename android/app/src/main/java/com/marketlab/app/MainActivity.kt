package com.marketlab.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.AssetManager
import android.graphics.Color
import android.os.Build
import android.os.Bundle
import android.view.View
import android.webkit.JavascriptInterface
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import androidx.core.content.pm.PackageInfoCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.ServerSocket
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicInteger

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var splashOverlay: LinearLayout
    private lateinit var splashStatus: TextView
    private lateinit var splashProgress: ProgressBar
    private lateinit var retryBtn: Button

    private val executor = Executors.newSingleThreadExecutor()
    private val notifId = AtomicInteger(1000)
    private var localPort = 8810
    private var loaded = false
    private var pendingTab: String = "picks"

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        runOnUiThread {
            webView.evaluateJavascript(
                "window.dispatchEvent(new CustomEvent('ml-notif-perm',{detail:${granted}}));",
                null
            )
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Respect status bar, notch cutout, and navigation bar cleanly on Android 15/16+
        WindowCompat.setDecorFitsSystemWindows(window, false)
        setContentView(R.layout.activity_main)

        window.statusBarColor = Color.parseColor("#06090E")
        window.navigationBarColor = Color.parseColor("#06090E")
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }

        val rootContainer = findViewById<View>(R.id.root_container)
        ViewCompat.setOnApplyWindowInsetsListener(rootContainer) { view, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout()
            )
            view.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }

        intent?.getStringExtra("open_tab")?.takeIf { it.isNotBlank() }?.let { pendingTab = it }
        createNotificationChannel()
        requestNotifPermIfNeeded(silent = true)

        webView = findViewById(R.id.webview)
        splashOverlay = findViewById(R.id.splash_overlay)
        splashStatus = findViewById(R.id.splash_status)
        splashProgress = findViewById(R.id.splash_progress)
        retryBtn = findViewById(R.id.retry_btn)

        configureWebView()

        retryBtn.setOnClickListener {
            retryBtn.visibility = View.GONE
            splashProgress.visibility = View.VISIBLE
            bootEngine()
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                if (webView.canGoBack()) {
                    webView.goBack()
                } else {
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            }
        })

        bootEngine()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        val tab = intent.getStringExtra("open_tab")
        if (!tab.isNullOrBlank()) {
            pendingTab = tab
            if (loaded) {
                val safe = tab.filter { it.isLetterOrDigit() }
                runOnUiThread {
                    webView.evaluateJavascript(
                        "if(window.mlShowTab)window.mlShowTab('$safe');",
                        null
                    )
                }
            }
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Market Lab Alerts",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Trade picks, market bias flips, and option setup alerts"
                enableVibration(true)
                enableLights(true)
                lightColor = Color.parseColor("#22D184")
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.createNotificationChannel(channel)
        }
    }

    private fun hasNotifPermission(): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            NotificationManagerCompat.from(this).areNotificationsEnabled()
        }
    }

    private fun requestNotifPermIfNeeded(silent: Boolean = false) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !hasNotifPermission()) {
            if (!silent || !shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun postLocalNotification(title: String, body: String, tab: String) {
        if (!hasNotifPermission()) {
            requestNotifPermIfNeeded(silent = false)
            return
        }
        val cleanTab = tab.filter { it.isLetterOrDigit() }.ifBlank { "picks" }
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra("open_tab", cleanTab)
        }
        val pi = PendingIntent.getActivity(
            this,
            cleanTab.hashCode(),
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val n = NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_stat_marketlab)
            .setColor(Color.parseColor("#22D184"))
            .setContentTitle(title.take(100))
            .setContentText(body.take(240))
            .setStyle(NotificationCompat.BigTextStyle().bigText(body.take(400)))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setAutoCancel(true)
            .setContentIntent(pi)
            .build()
        try {
            NotificationManagerCompat.from(this).notify(notifId.incrementAndGet(), n)
        } catch (_: SecurityException) {
            // Permission revoked meanwhile
        }
    }

    inner class AppBridge {
        @JavascriptInterface
        fun isAndroidApp(): Boolean = true

        @JavascriptInterface
        fun hasNotificationPermission(): Boolean = hasNotifPermission()

        @JavascriptInterface
        fun requestNotificationPermission() {
            runOnUiThread { requestNotifPermIfNeeded(silent = false) }
        }

        @JavascriptInterface
        fun notify(title: String, body: String, tab: String) {
            runOnUiThread { postLocalNotification(title, body, tab) }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        val s = webView.settings
        s.javaScriptEnabled = true
        s.domStorageEnabled = true
        s.databaseEnabled = true
        s.cacheMode = WebSettings.LOAD_DEFAULT
        s.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        s.useWideViewPort = true
        s.loadWithOverviewMode = true
        s.setSupportMultipleWindows(false)
        s.mediaPlaybackRequiresUserGesture = false

        webView.addJavascriptInterface(AppBridge(), "MLAndroid")
        webView.setBackgroundColor(Color.parseColor("#06090E"))
        webView.overScrollMode = View.OVER_SCROLL_NEVER
        webView.isVerticalScrollBarEnabled = true
        webView.isHorizontalScrollBarEnabled = false
        webView.webChromeClient = WebChromeClient()
        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url ?: return false
                val host = url.host ?: ""
                if (host == "127.0.0.1" || host == "localhost") {
                    return false
                }
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, url))
                    true
                } catch (_: Exception) {
                    false
                }
            }

            override fun onPageFinished(view: WebView, url: String) {
                super.onPageFinished(view, url)
                if (!loaded && (url.startsWith("http://127.0.0.1") || url.startsWith("http://localhost"))) {
                    loaded = true
                    webView.visibility = View.VISIBLE
                    splashOverlay.animate()
                        .alpha(0f)
                        .setDuration(360)
                        .withEndAction { splashOverlay.visibility = View.GONE }
                        .start()
                }
            }
        }
    }

    private fun setStatus(msg: String) {
        runOnUiThread { splashStatus.text = msg }
    }

    private fun showError(msg: String) {
        runOnUiThread {
            splashProgress.visibility = View.GONE
            splashStatus.text = msg
            retryBtn.visibility = View.VISIBLE
        }
    }

    private fun pickPort(): Int {
        return try {
            ServerSocket(8810).use { it.localPort }
        } catch (_: Exception) {
            ServerSocket(0).use { it.localPort }
        }
    }

    private fun copyAssetsIfNeeded(assetRoot: String, destDir: File) {
        val stamp = File(destDir, ".ml_version")
        val current = PackageInfoCompat.getLongVersionCode(packageManager.getPackageInfo(packageName, 0)).toString()
        if (stamp.exists() && stamp.readText().trim() == current) return
        if (destDir.exists()) destDir.deleteRecursively()
        destDir.mkdirs()
        copyAssetRecursive(assets, assetRoot, destDir)
        stamp.writeText(current)
    }

    private fun copyAssetRecursive(am: AssetManager, path: String, dest: File) {
        val children = am.list(path) ?: return
        if (children.isEmpty()) {
            dest.parentFile?.mkdirs()
            am.open(path).use { input ->
                FileOutputStream(dest).use { output -> input.copyTo(output) }
            }
        } else {
            dest.mkdirs()
            for (child in children) {
                copyAssetRecursive(am, "$path/$child", File(dest, child))
            }
        }
    }

    private fun waitUntilReady(port: Int, pyEntry: com.chaquo.python.PyObject): Boolean {
        val deadline = System.currentTimeMillis() + 60_000L
        while (System.currentTimeMillis() < deadline) {
            val st = pyEntry.callAttr("get_status").toString()
            if (st == "error") {
                val err = pyEntry.callAttr("get_error").toString().take(420)
                throw IllegalStateException("Engine failed:\n$err")
            }
            try {
                val conn = (URL("http://127.0.0.1:$port/api/status").openConnection() as HttpURLConnection).apply {
                    connectTimeout = 800
                    readTimeout = 800
                    requestMethod = "GET"
                }
                val code = conn.responseCode
                conn.disconnect()
                if (code in 200..499) return true
            } catch (_: Exception) {
                // Server is still warming up
            }
            Thread.sleep(280)
        }
        return false
    }

    private fun bootEngine() {
        executor.execute {
            try {
                setStatus("Preparing Market Lab assets…")
                val webDir = File(filesDir, "web")
                val seedDir = File(filesDir, "seed_data")
                val dataDir = File(filesDir, "data").apply { mkdirs() }
                copyAssetsIfNeeded("web", webDir)
                copyAssetsIfNeeded("seed_data", seedDir)

                setStatus("Starting embedded Python 3.13…")
                if (!Python.isStarted()) {
                    Python.start(AndroidPlatform(this))
                }
                val py = Python.getInstance()
                val entry = py.getModule("android_entry")

                localPort = pickPort()
                setStatus("Launching NSE & Options engine…")
                entry.callAttr("start", dataDir.absolutePath, webDir.absolutePath, seedDir.absolutePath, localPort)

                val ok = waitUntilReady(localPort, entry)
                if (!ok) {
                    showError("Local server timed out while starting. Tap Retry.")
                    return@execute
                }

                val targetTab = pendingTab.filter { it.isLetterOrDigit() }.ifBlank { "picks" }
                setStatus("Opening dashboard…")
                runOnUiThread {
                    webView.loadUrl("http://127.0.0.1:$localPort/#$targetTab")
                }
            } catch (e: Exception) {
                showError(e.message ?: "Failed to start Market Lab.")
            }
        }
    }

    override fun onDestroy() {
        executor.shutdownNow()
        super.onDestroy()
    }

    companion object {
        private const val CHANNEL_ID = "market_lab_alerts"
    }
}
