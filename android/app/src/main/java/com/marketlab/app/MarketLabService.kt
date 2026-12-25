package com.marketlab.app

import android.app.NotificationManager
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.ServiceCompat
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.TimeUnit

class MarketLabService : Service() {

    private var scheduler: ScheduledExecutorService? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        MarketLabAlerts.createChannels(this)
        MarketLabAlerts.isBackgroundRunning = true
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopScanner()
            return START_NOT_STICKY
        }

        val notif = MarketLabAlerts.buildScannerNotification(
            this,
            "Monitoring fresh picks & NIFTY options"
        )
        try {
            val fgsType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC
            } else {
                0
            }
            ServiceCompat.startForeground(this, MarketLabAlerts.SCANNER_NOTIF_ID, notif, fgsType)
        } catch (_: Exception) {
            stopSelf()
            return START_NOT_STICKY
        }

        ensureLoopStarted()
        return START_STICKY
    }

    private fun ensureLoopStarted() {
        if (scheduler != null) return
        val exec = Executors.newSingleThreadScheduledExecutor()
        scheduler = exec
        exec.schedule({ runLoop(exec) }, 15, TimeUnit.SECONDS)
    }

    private fun runLoop(exec: ScheduledExecutorService) {
        if (exec.isShutdown) return
        val cfg = MarketLabAlerts.getConfig(this)
        if (!cfg.optBoolean("on", true) || !cfg.optBoolean("bg", true) || !MarketLabAlerts.hasPermission(this)) {
            stopScanner()
            return
        }
        try {
            val port = MarketLabEngine.ensureStarted(this)
            val fired = MarketLabAlerts.runScan(this, port, manual = false)
            val label = if (MarketLabAlerts.isMarketHoursIst()) {
                "Market OPEN · last check ${MarketLabAlerts.istClock()} IST" + (if (fired > 0) " ($fired alert)" else "")
            } else {
                "Idle (market closed) · checked ${MarketLabAlerts.istClock()} IST"
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.notify(
                MarketLabAlerts.SCANNER_NOTIF_ID,
                MarketLabAlerts.buildScannerNotification(this, label)
            )
        } catch (_: Exception) {
            // Keep service alive and retry on next cycle
        }
        val nextSec = if (MarketLabAlerts.isMarketHoursIst()) 120L else 300L
        if (!exec.isShutdown) {
            try {
                exec.schedule({ runLoop(exec) }, nextSec, TimeUnit.SECONDS)
            } catch (_: Exception) {
            }
        }
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        // Android 15 dataSync foreground service 6-hour limit reached — stop gracefully without crash
        stopScanner()
    }

    private fun stopScanner() {
        scheduler?.shutdownNow()
        scheduler = null
        MarketLabAlerts.isBackgroundRunning = false
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        scheduler?.shutdownNow()
        scheduler = null
        MarketLabAlerts.isBackgroundRunning = false
        super.onDestroy()
    }

    companion object {
        const val ACTION_START = "com.marketlab.app.ACTION_START_SCANNER"
        const val ACTION_STOP = "com.marketlab.app.ACTION_STOP_SCANNER"
    }
}
