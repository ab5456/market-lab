package com.marketlab.app

import android.content.Context
import androidx.work.Worker
import androidx.work.WorkerParameters

class MarketScanWorker(
    appContext: Context,
    params: WorkerParameters
) : Worker(appContext, params) {

    override fun doWork(): Result {
        val cfg = MarketLabAlerts.getConfig(applicationContext)
        if (!cfg.optBoolean("on", true) || !cfg.optBoolean("bg", true)) {
            return Result.success()
        }
        if (!MarketLabAlerts.hasPermission(applicationContext)) {
            return Result.success()
        }
        // If the foreground scanner service is already actively polling, skip duplicate work
        if (MarketLabAlerts.isBackgroundRunning) {
            return Result.success()
        }
        return try {
            val port = MarketLabEngine.ensureStarted(applicationContext)
            MarketLabAlerts.runScan(applicationContext, port, manual = false)
            Result.success()
        } catch (_: Exception) {
            Result.retry()
        }
    }
}
