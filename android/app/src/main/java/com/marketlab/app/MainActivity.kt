package com.marketlab.app

import android.Manifest
import android.annotation.SuppressLint
import android.content.ContentValues
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.provider.Settings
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
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import java.io.File
import java.io.FileOutputStream
import java.util.concurrent.Executors

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var splashOverlay: LinearLayout
    private lateinit var splashStatus: TextView
    private lateinit var splashProgress: ProgressBar
    private lateinit var retryBtn: Button

    private val executor = Executors.newSingleThreadExecutor()
    private var localPort = 8810
    private var loaded = false
    private var pendingTab: String = "picks"

    private val notifPermLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { granted ->
        if (granted) {
            MarketLabAlerts.syncBackground(this, startServiceNow = true)
        }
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
        MarketLabAlerts.createChannels(this)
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

    override fun onResume() {
        super.onResume()
        if (loaded) {
            webView.evaluateJavascript(
                "window.dispatchEvent(new CustomEvent('ml-alerts-refresh'));",
                null
            )
        }
    }

    private fun requestNotifPermIfNeeded(silent: Boolean = false) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !MarketLabAlerts.hasPermission(this)) {
            if (!silent || !shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)) {
                notifPermLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun openAppBatterySettings() {
        try {
            val intent = Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS).apply {
                data = Uri.fromParts("package", packageName, null)
            }
            startActivity(intent)
        } catch (_: Exception) {
            try {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            } catch (_: Exception) {
            }
        }
    }

    inner class AppBridge {
        @JavascriptInterface
        fun isAndroidApp(): Boolean = true

        @JavascriptInterface
        fun hasNotificationPermission(): Boolean = MarketLabAlerts.hasPermission(this@MainActivity)

        @JavascriptInterface
        fun requestNotificationPermission() {
            runOnUiThread { requestNotifPermIfNeeded(silent = false) }
        }

        @JavascriptInterface
        fun notify(title: String, body: String, tab: String) {
            runOnUiThread {
                if (!MarketLabAlerts.hasPermission(this@MainActivity)) {
                    requestNotifPermIfNeeded(silent = false)
                }
                MarketLabAlerts.postAlert(this@MainActivity, title, body, tab)
            }
        }

        @JavascriptInterface
        fun setAlertConfig(json: String) {
            MarketLabAlerts.saveConfig(this@MainActivity, json)
        }

        @JavascriptInterface
        fun getAlertConfig(): String = MarketLabAlerts.getConfig(this@MainActivity).toString()

        @JavascriptInterface
        fun getAlertLog(): String = MarketLabAlerts.getLogJson(this@MainActivity)

        @JavascriptInterface
        fun clearAlertLog() {
            MarketLabAlerts.clearLog(this@MainActivity)
        }

        @JavascriptInterface
        fun isBackgroundRunning(): Boolean = MarketLabAlerts.isBackgroundRunning

        @JavascriptInterface
        fun runNativeScan(): Int {
            return if (MarketLabEngine.ready) {
                MarketLabAlerts.runScan(this@MainActivity, localPort, manual = true)
            } else {
                0
            }
        }

        @JavascriptInterface
        fun openBatterySettings() {
            runOnUiThread { openAppBatterySettings() }
        }

        @JavascriptInterface
        fun getAppVersion(): String {
            return try {
                val pInfo = packageManager.getPackageInfo(packageName, 0)
                pInfo.versionName ?: "1.0.8"
            } catch (_: Exception) {
                "1.0.8"
            }
        }

        @JavascriptInterface
        fun saveCsv(filename: String, content: String): String {
            val safeName = filename.replace(Regex("[^A-Za-z0-9._-]"), "_").ifBlank { "marketlab-export.csv" }
            return try {
                val bytes = content.toByteArray(Charsets.UTF_8)
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                    val values = ContentValues().apply {
                        put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                        put(MediaStore.Downloads.MIME_TYPE, "text/csv")
                        put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
                        put(MediaStore.Downloads.IS_PENDING, 1)
                    }
                    val resolver = contentResolver
                    val uri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                        ?: return "error:Could not create file in Downloads"
                    resolver.openOutputStream(uri)?.use { it.write(bytes) }
                        ?: return "error:Could not open Downloads stream"
                    values.clear()
                    values.put(MediaStore.Downloads.IS_PENDING, 0)
                    resolver.update(uri, values, null, null)
                } else {
                    @Suppress("DEPRECATION")
                    val dir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS)
                    if (!dir.exists()) dir.mkdirs()
                    FileOutputStream(File(dir, safeName)).use { it.write(bytes) }
                }
                runOnUiThread {
                    Toast.makeText(this@MainActivity, "Saved to Downloads/$safeName", Toast.LENGTH_LONG).show()
                }
                "ok:$safeName"
            } catch (e: Exception) {
                runOnUiThread {
                    Toast.makeText(this@MainActivity, "CSV save failed: ${e.message}", Toast.LENGTH_LONG).show()
                }
                "error:${e.message ?: "Save failed"}"
            }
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

    private fun bootEngine() {
        executor.execute {
            try {
                localPort = MarketLabEngine.ensureStarted(applicationContext) { msg ->
                    setStatus(msg)
                }
                runOnUiThread {
                    MarketLabAlerts.syncBackground(this@MainActivity, startServiceNow = true)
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
}
