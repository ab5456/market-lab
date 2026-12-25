package com.marketlab.app

import android.annotation.SuppressLint
import android.content.Intent
import android.content.res.AssetManager
import android.graphics.Color
import android.os.Bundle
import android.view.View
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
import androidx.appcompat.app.AppCompatActivity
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

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private lateinit var splashOverlay: LinearLayout
    private lateinit var splashStatus: TextView
    private lateinit var splashProgress: ProgressBar
    private lateinit var retryBtn: Button

    private val executor = Executors.newSingleThreadExecutor()
    private var localPort = 8810
    private var loaded = false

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
        val current = packageManager.getPackageInfo(packageName, 0).longVersionCode.toString()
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

                setStatus("Opening dashboard…")
                runOnUiThread {
                    webView.loadUrl("http://127.0.0.1:$localPort/#picks")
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
