package com.marketlab.app

import android.content.Context
import android.content.res.AssetManager
import androidx.core.content.pm.PackageInfoCompat
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.ServerSocket
import java.net.URL

object MarketLabEngine {
    private val lock = Any()

    @Volatile
    var port: Int = 8810
        private set

    @Volatile
    var ready: Boolean = false
        private set

    private fun pickPort(): Int {
        return try {
            ServerSocket(8810).use { it.localPort }
        } catch (_: Exception) {
            ServerSocket(0).use { it.localPort }
        }
    }

    private fun copyAssetsIfNeeded(context: Context, assetRoot: String, destDir: File) {
        val stamp = File(destDir, ".ml_version")
        val current = PackageInfoCompat.getLongVersionCode(
            context.packageManager.getPackageInfo(context.packageName, 0)
        ).toString()
        if (stamp.exists() && stamp.readText().trim() == current) return
        if (destDir.exists()) destDir.deleteRecursively()
        destDir.mkdirs()
        copyAssetRecursive(context.assets, assetRoot, destDir)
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

    fun isServerUp(p: Int = port, timeoutMs: Int = 900): Boolean {
        return try {
            val conn = (URL("http://127.0.0.1:$p/api/status").openConnection() as HttpURLConnection).apply {
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                requestMethod = "GET"
            }
            val code = conn.responseCode
            conn.disconnect()
            code in 200..499
        } catch (_: Exception) {
            false
        }
    }

    fun ensureStarted(context: Context, onStatus: ((String) -> Unit)? = null): Int {
        val appCtx = context.applicationContext
        if (ready && isServerUp(port)) {
            return port
        }
        synchronized(lock) {
            if (ready && isServerUp(port)) {
                return port
            }
            onStatus?.invoke("Preparing Market Lab assets…")
            val webDir = File(appCtx.filesDir, "web")
            val seedDir = File(appCtx.filesDir, "seed_data")
            val dataDir = File(appCtx.filesDir, "data").apply { mkdirs() }
            copyAssetsIfNeeded(appCtx, "web", webDir)
            copyAssetsIfNeeded(appCtx, "seed_data", seedDir)

            onStatus?.invoke("Starting embedded Python 3.13…")
            if (!Python.isStarted()) {
                Python.start(AndroidPlatform(appCtx))
            }
            val py = Python.getInstance()
            val entry = py.getModule("android_entry")
            val curStatus = entry.callAttr("get_status").toString()
            val targetPort = if (curStatus == "serving" || curStatus == "starting") {
                entry.callAttr("get_port").toInt()
            } else {
                pickPort()
            }
            port = targetPort

            onStatus?.invoke("Launching NSE & Options engine…")
            if (curStatus != "serving" && curStatus != "starting") {
                entry.callAttr("start", dataDir.absolutePath, webDir.absolutePath, seedDir.absolutePath, targetPort)
            }

            val deadline = System.currentTimeMillis() + 60_000L
            while (System.currentTimeMillis() < deadline) {
                val st = entry.callAttr("get_status").toString()
                if (st == "error") {
                    val err = entry.callAttr("get_error").toString().take(420)
                    throw IllegalStateException("Engine failed:\n$err")
                }
                if (isServerUp(targetPort, timeoutMs = 800)) {
                    ready = true
                    return targetPort
                }
                Thread.sleep(280)
            }
            throw IllegalStateException("Local server timed out while starting. Tap Retry.")
        }
    }
}
