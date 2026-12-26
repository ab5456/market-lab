package com.marketlab.app

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import androidx.work.Constraints
import androidx.work.ExistingPeriodicWorkPolicy
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger

object MarketLabAlerts {
    const val ALERT_CHANNEL_ID = "market_lab_alerts"
    const val SCANNER_CHANNEL_ID = "market_lab_scanner"
    const val SCANNER_NOTIF_ID = 4201
    private const val PREFS_NAME = "ml_alerts"
    private const val KEY_CFG = "cfg"
    private const val KEY_SEEN = "seen"
    private const val KEY_LOG = "log"
    private const val WORK_NAME = "ml_bg_scan"
    private const val COOLDOWN_MS = 15L * 60L * 1000L

    private val notifId = AtomicInteger(1000)

    @Volatile
    var isBackgroundRunning: Boolean = false

    private fun prefs(context: Context) =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun createChannels(context: Context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = context.getSystemService(NotificationManager::class.java) ?: return
            val alerts = NotificationChannel(
                ALERT_CHANNEL_ID,
                "Market Lab Alerts",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Trade picks, market bias flips, and option setup alerts"
                enableVibration(true)
                enableLights(true)
                lightColor = Color.parseColor("#22D184")
            }
            val scanner = NotificationChannel(
                SCANNER_CHANNEL_ID,
                "Background Scanner Status",
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = "Silent ongoing status while Market Lab scans in the background"
                setShowBadge(false)
                enableVibration(false)
                enableLights(false)
            }
            nm.createNotificationChannel(alerts)
            nm.createNotificationChannel(scanner)
        }
    }

    fun isOnline(context: Context): Boolean {
        val cm = context.applicationContext.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return false
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            val net = cm.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(net) ?: return false
            caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
                caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
        } else {
            @Suppress("DEPRECATION")
            cm.activeNetworkInfo?.isConnected == true
        }
    }

    fun hasPermission(context: Context): Boolean {
        return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            ContextCompat.checkSelfPermission(
                context,
                Manifest.permission.POST_NOTIFICATIONS
            ) == PackageManager.PERMISSION_GRANTED
        } else {
            NotificationManagerCompat.from(context).areNotificationsEnabled()
        }
    }

    fun defaultConfig(): JSONObject = JSONObject().apply {
        put("on", true)
        put("bg", true)
        put("picks", true)
        put("daily1", true)
        put("opt2", true)
        put("score", 70)
        put("bias", true)
        put("opt", true)
    }

    fun getConfig(context: Context): JSONObject {
        val raw = prefs(context).getString(KEY_CFG, null) ?: return defaultConfig()
        return try {
            val d = defaultConfig()
            val o = JSONObject(raw)
            d.keys().forEach { k -> if (o.has(k)) d.put(k, o.get(k)) }
            d
        } catch (_: Exception) {
            defaultConfig()
        }
    }

    fun saveConfig(context: Context, jsonStr: String): JSONObject {
        val merged = defaultConfig()
        try {
            val o = JSONObject(jsonStr)
            merged.keys().forEach { k -> if (o.has(k)) merged.put(k, o.get(k)) }
        } catch (_: Exception) {
            // Keep defaults on parse failure
        }
        prefs(context).edit().putString(KEY_CFG, merged.toString()).apply()
        syncBackground(context)
        return merged
    }

    fun getLogJson(context: Context): String {
        return prefs(context).getString(KEY_LOG, "[]") ?: "[]"
    }

    fun clearLog(context: Context) {
        prefs(context).edit()
            .putString(KEY_LOG, "[]")
            .remove(KEY_SEEN)
            .apply()
    }

    private fun istDay(): String {
        return SimpleDateFormat("yyyy-MM-dd", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("Asia/Kolkata")
        }.format(Date())
    }

    fun istClock(): String {
        return SimpleDateFormat("HH:mm", Locale.US).apply {
            timeZone = TimeZone.getTimeZone("Asia/Kolkata")
        }.format(Date())
    }

    fun isMarketHoursIst(): Boolean {
        val cal = Calendar.getInstance(TimeZone.getTimeZone("Asia/Kolkata"))
        val dow = cal.get(Calendar.DAY_OF_WEEK)
        if (dow == Calendar.SATURDAY || dow == Calendar.SUNDAY) return false
        val mins = cal.get(Calendar.HOUR_OF_DAY) * 60 + cal.get(Calendar.MINUTE)
        return mins in (9 * 60)..(15 * 60 + 40)
    }

    private fun appendLog(context: Context, title: String, body: String, tab: String) {
        val arr = try {
            JSONArray(getLogJson(context))
        } catch (_: Exception) {
            JSONArray()
        }
        val entry = JSONObject().apply {
            put("title", title)
            put("body", body)
            put("tab", tab)
            put("time", istClock())
        }
        val next = JSONArray()
        next.put(entry)
        for (i in 0 until minOf(arr.length(), 19)) {
            next.put(arr.get(i))
        }
        prefs(context).edit().putString(KEY_LOG, next.toString()).apply()
    }

    fun postAlert(context: Context, title: String, body: String, tab: String) {
        if (!isOnline(context)) return
        createChannels(context)
        val cleanTab = tab.filter { it.isLetterOrDigit() }.ifBlank { "picks" }
        appendLog(context, title, body, cleanTab)
        if (!hasPermission(context)) return

        val openIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra("open_tab", cleanTab)
        }
        val pi = PendingIntent.getActivity(
            context,
            cleanTab.hashCode(),
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val n = NotificationCompat.Builder(context, ALERT_CHANNEL_ID)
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
            NotificationManagerCompat.from(context).notify(notifId.incrementAndGet(), n)
        } catch (_: SecurityException) {
            // Permission revoked meanwhile
        }
    }

    fun buildScannerNotification(context: Context, statusText: String): Notification {
        createChannels(context)
        val openIntent = Intent(context, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            putExtra("open_tab", "picks")
        }
        val openPi = PendingIntent.getActivity(
            context,
            4202,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val stopIntent = Intent(context, MarketLabService::class.java).apply {
            action = MarketLabService.ACTION_STOP
        }
        val stopPi = PendingIntent.getService(
            context,
            4203,
            stopIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(context, SCANNER_CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_stat_marketlab)
            .setColor(Color.parseColor("#22D184"))
            .setContentTitle("Market Lab Scanner Active")
            .setContentText(statusText)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(openPi)
            .addAction(0, "Stop", stopPi)
            .build()
    }

    private fun fetchJson(urlStr: String, timeoutMs: Int = 12_000): JSONObject? {
        return try {
            val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
                connectTimeout = timeoutMs
                readTimeout = timeoutMs
                requestMethod = "GET"
            }
            if (conn.responseCode in 200..299) {
                val txt = conn.inputStream.bufferedReader().use { it.readText() }
                conn.disconnect()
                JSONObject(txt)
            } else {
                conn.disconnect()
                null
            }
        } catch (_: Exception) {
            null
        }
    }

    @Synchronized
    fun runScan(context: Context, port: Int, manual: Boolean = false): Int {
        if (!isOnline(context)) return 0
        val cfg = getConfig(context)
        if (!cfg.optBoolean("on", true) && !manual) return 0

        val today = istDay()
        val now = System.currentTimeMillis()
        var seen = try {
            JSONObject(prefs(context).getString(KEY_SEEN, null) ?: "{}")
        } catch (_: Exception) {
            JSONObject()
        }
        if (seen.optString("day") != today) {
            seen = JSONObject().apply {
                put("day", today)
                put("keys", JSONObject())
                put("lastBias", "")
                put("lastBiasAt", 0L)
                put("lastOpt", "")
                put("lastOptAt", 0L)
            }
        }
        val keys = seen.optJSONObject("keys") ?: JSONObject().also { seen.put("keys", it) }
        val minScore = cfg.optInt("score", 70).coerceIn(50, 95)
        var found = 0

        val pk = fetchJson("http://127.0.0.1:$port/api/sm/picks?risk=1000&limit=12")
        if (pk != null) {
            val breadth = pk.optJSONObject("breadth")
            val ready = (breadth?.optInt("total", 0) ?: 0) >= 30
            if (ready && cfg.optBoolean("bias", true)) {
                val bias = pk.optString("bias", "")
                val lastBias = seen.optString("lastBias", "")
                val lastBiasAt = seen.optLong("lastBiasAt", 0L)
                if (bias.isNotBlank()) {
                    if (lastBias.isNotBlank() && lastBias != bias && now - lastBiasAt >= COOLDOWN_MS) {
                        val note = pk.optString("bias_note").ifBlank { "Bias changed from $lastBias to $bias" }
                        postAlert(context, "Market Bias Shift: $bias", note, "picks")
                        seen.put("lastBiasAt", now)
                        found++
                    }
                    seen.put("lastBias", bias)
                }
            }
            if (ready && cfg.optBoolean("picks", true)) {
                val lists = listOf(pk.optJSONArray("buy_picks"), pk.optJSONArray("sell_picks"))
                outer@ for (arr in lists) {
                    if (arr == null) continue
                    for (i in 0 until arr.length()) {
                        val p = arr.optJSONObject(i) ?: continue
                        val sc = p.optInt("score", 0)
                        val ext = p.optString("ext_flag", "")
                        if (sc >= minScore && ext == "FRESH") {
                            val sym = p.optString("sym")
                            val act = p.optString("action")
                            val k = "pk:$sym:$act"
                            if (!keys.has(k)) {
                                keys.put(k, 1)
                                postAlert(
                                    context,
                                    "$act $sym · $sc/100 (FRESH)",
                                    "Entry ₹${p.optString("entry")} · SL ₹${p.optString("stop")} · T1 ₹${p.optString("target1")} (${p.optString("rr1")})",
                                    "picks"
                                )
                                found++
                                if (found >= 2) break@outer
                            }
                        }
                    }
                }
            }
        }

        if (cfg.optBoolean("daily1", true)) {
            val d1 = fetchJson("http://127.0.0.1:$port/api/sm/daily1?capital=50000&risk=500&limit=6", timeoutMs = 15_000)
            val arr = d1?.optJSONArray("items")
            if (arr != null) {
                val threshold = minOf(minScore, 68)
                for (i in 0 until arr.length()) {
                    val x = arr.optJSONObject(i) ?: continue
                    val st = x.optString("status")
                    val sc = x.optInt("score", 0)
                    if (st == "READY" && sc >= threshold) {
                        val sym = x.optString("sym")
                        val act = x.optString("action")
                        val k = "d1:$sym:$act"
                        if (!keys.has(k)) {
                            keys.put(k, 1)
                            val p = x.optJSONObject("plan")
                            val nw = x.optJSONObject("news")
                            val entry = p?.optString("entry").orEmpty()
                            val stop = p?.optString("stop").orEmpty()
                            val slPct = p?.optString("sl_pct").orEmpty()
                            val t1 = p?.optString("target1").orEmpty()
                            val sent = nw?.optString("sentiment", "NEUTRAL") ?: "NEUTRAL"
                            postAlert(
                                context,
                                "1% Daily $act: $sym · $sc/100",
                                "Entry ₹$entry · SL ₹$stop (-$slPct%) · T1 ₹$t1 (+1% net) · News: $sent",
                                "daily1"
                            )
                            found++
                            if (found >= 3) break
                        }
                    }
                }
            }
        }

        if (cfg.optBoolean("opt2", true)) {
            val o2 = fetchJson("http://127.0.0.1:$port/api/options/daily2?sym=ALL&capital=25000&risk=1500", timeoutMs = 15_000)
            val arr = o2?.optJSONArray("items")
            if (arr != null) {
                val threshold = minOf(minScore, 68)
                for (i in 0 until arr.length()) {
                    val x = arr.optJSONObject(i) ?: continue
                    val st = x.optString("status")
                    val sc = x.optInt("score", 0)
                    if (st == "READY" && sc >= threshold) {
                        val id = x.optString("id")
                        val k = "o2:$id"
                        if (!keys.has(k)) {
                            keys.put(k, 1)
                            val contract = x.optString("contract").ifBlank { id }
                            val entry = x.optString("entry")
                            val stop = x.optString("stop")
                            val slPct = x.optString("sl_pct")
                            val t1 = x.optString("target1")
                            val srcLabel = if (x.optString("source") == "nse_live") "LIVE NSE" else "Model"
                            postAlert(
                                context,
                                "Options 2%: $contract · $sc/100",
                                "Entry ₹$entry · SL ₹$stop (-$slPct%) · T1 ₹$t1 (+2% net) · $srcLabel",
                                "opt2"
                            )
                            found++
                            if (found >= 4) break
                        }
                    }
                }
            }
        }

        if (cfg.optBoolean("opt", true)) {
            val op = fetchJson("http://127.0.0.1:$port/api/options/chain?sym=NIFTY")
            if (op != null && op.optDouble("spot", 0.0) > 0.0) {
                val setups = op.optJSONArray("setups")
                val s0 = if (setups != null && setups.length() > 0) setups.optJSONObject(0) else null
                val act = s0?.optString("action").orEmpty()
                val src = op.optString("source")
                if (act.isNotBlank()) {
                    val sig = "$act:$src"
                    val lastOpt = seen.optString("lastOpt", "")
                    val lastOptAt = seen.optLong("lastOptAt", 0L)
                    if (lastOpt.isNotBlank() && lastOpt != sig && now - lastOptAt >= COOLDOWN_MS) {
                        val srcLabel = if (src == "nse_live") "LIVE NSE" else "Model"
                        postAlert(
                            context,
                            "NIFTY Option Setup: $act",
                            "${s0?.optString("title")} · Entry ₹${s0?.optString("entry")} · PCR ${op.optString("pcr")} ($srcLabel)",
                            "options"
                        )
                        seen.put("lastOptAt", now)
                        found++
                    }
                    seen.put("lastOpt", sig)
                }
            }
        }

        val pp = fetchJson("http://127.0.0.1:$port/api/paper/state", timeoutMs = 10_000)
        val ppClosed = pp?.optJSONArray("closed")
        if (ppClosed != null) {
            for (i in 0 until minOf(ppClosed.length(), 10)) {
                val c = ppClosed.optJSONObject(i) ?: continue
                val reason = c.optString("reason")
                if (reason != "SL HIT" && reason != "TARGET 1 HIT") continue
                val cid = c.optString("id")
                val cts = c.optLong("closed_ts", 0L)
                if (cid.isBlank() || now / 1000L - cts > 86_400L) continue
                val k = "pp:$cid"
                if (!keys.has(k)) {
                    keys.put(k, 1)
                    val lbl = c.optString("label").ifBlank { c.optString("sym") }
                    val exitPx = c.optString("exit")
                    val net = c.optDouble("net_pnl", 0.0)
                    val netTxt = if (net >= 0) "+₹${net.toInt()}" else "-₹${kotlin.math.abs(net).toInt()}"
                    postAlert(
                        context,
                        "Paper $reason: $lbl",
                        "Auto-exited @ ₹$exitPx ($netTxt net after est. charges)",
                        "paper"
                    )
                    found++
                }
            }
        }

        prefs(context).edit().putString(KEY_SEEN, seen.toString()).apply()
        if (manual && found == 0) {
            postAlert(
                context,
                "Market Lab Scan Complete",
                "No new fresh high-score alerts right now. Background scanner keeps monitoring.",
                "picks"
            )
        }
        return found
    }

    fun syncBackground(context: Context, startServiceNow: Boolean = true) {
        val appCtx = context.applicationContext
        val cfg = getConfig(appCtx)
        val enabled = cfg.optBoolean("on", true) && cfg.optBoolean("bg", true) && hasPermission(appCtx)
        val wm = WorkManager.getInstance(appCtx)
        if (enabled) {
            val req = PeriodicWorkRequestBuilder<MarketScanWorker>(15, TimeUnit.MINUTES)
                .setConstraints(
                    Constraints.Builder()
                        .setRequiredNetworkType(NetworkType.CONNECTED)
                        .build()
                )
                .build()
            wm.enqueueUniquePeriodicWork(WORK_NAME, ExistingPeriodicWorkPolicy.UPDATE, req)
            if (startServiceNow && !isBackgroundRunning) {
                try {
                    val svc = Intent(appCtx, MarketLabService::class.java).apply {
                        action = MarketLabService.ACTION_START
                    }
                    ContextCompat.startForegroundService(appCtx, svc)
                } catch (_: Exception) {
                    // Android 12+ may restrict starting FGS from background; WorkManager fallback remains scheduled
                }
            }
        } else {
            wm.cancelUniqueWork(WORK_NAME)
            if (isBackgroundRunning) {
                try {
                    val svc = Intent(appCtx, MarketLabService::class.java).apply {
                        action = MarketLabService.ACTION_STOP
                    }
                    appCtx.startService(svc)
                } catch (_: Exception) {
                }
            }
        }
    }
}
