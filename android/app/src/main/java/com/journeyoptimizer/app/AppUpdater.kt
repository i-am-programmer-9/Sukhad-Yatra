package com.journeyoptimizer.app

import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings
import androidx.core.content.FileProvider
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL

data class UpdateInfo(
    val version: String,
    val apkUrl: String,
    val releaseUrl: String,
    val releaseNotes: String
)

object AppUpdater {
    fun currentVersionName(context: Context): String {
        return runCatching {
            context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "0.0.0"
        }.getOrDefault("0.0.0")
    }

    /** Return true if [latest] is strictly newer than [current] (e.g. "1.0.1" > "1.0.0"). */
    fun isNewerVersion(latest: String, current: String): Boolean {
        fun parts(v: String): List<Int> =
            v.trim().removePrefix("v").removePrefix("V")
                .substringBefore('-')
                .split('.')
                .map { it.toIntOrNull() ?: 0 }

        val l = parts(latest)
        val c = parts(current)
        val maxLen = maxOf(l.size, c.size)
        for (i in 0 until maxLen) {
            val lv = l.getOrElse(i) { 0 }
            val cv = c.getOrElse(i) { 0 }
            if (lv != cv) return lv > cv
        }
        return false
    }

    /** Check GitHub Releases API for a newer APK asset. Returns null if up-to-date or unreachable. */
    fun checkForUpdate(context: Context, githubRepo: String): UpdateInfo? {
        val repo = githubRepo.trim().trim('/')
        if (repo.isEmpty() || '/' !in repo) return null

        val conn = (URL("https://api.github.com/repos/$repo/releases/latest").openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 10_000
            readTimeout = 10_000
            setRequestProperty("Accept", "application/vnd.github+json")
            setRequestProperty("User-Agent", "JourneyOptimizer-Android")
        }
        return try {
            if (conn.responseCode !in 200..299) return null
            val body = conn.inputStream.bufferedReader().use { it.readText() }
            val json = JSONObject(body)
            val tag = json.optString("tag_name").trim()
            if (tag.isEmpty()) return null
            val current = currentVersionName(context)
            if (!isNewerVersion(tag, current)) return null

            val releaseUrl = json.optString("html_url").trim()
            val assets = json.optJSONArray("assets")
            var apkUrl = ""
            if (assets != null) {
                for (i in 0 until assets.length()) {
                    val asset = assets.optJSONObject(i) ?: continue
                    val name = asset.optString("name")
                    if (name.endsWith(".apk", ignoreCase = true)) {
                        apkUrl = asset.optString("browser_download_url")
                        if (apkUrl.isNotEmpty()) break
                    }
                }
            }
            if (apkUrl.isEmpty() && releaseUrl.isEmpty()) return null

            UpdateInfo(
                version = tag.removePrefix("v").removePrefix("V"),
                apkUrl = apkUrl,
                releaseUrl = releaseUrl.ifEmpty { apkUrl },
                releaseNotes = json.optString("body").trim()
            )
        } catch (_: Exception) {
            null
        } finally {
            conn.disconnect()
        }
    }

    /**
     * Download the APK to app cache (following GitHub redirects) and launch the Android installer.
     * Should be called from a background thread (e.g. Dispatchers.IO).
     */
    fun downloadAndInstall(
        context: Context,
        apkUrl: String,
        onProgress: (Int) -> Unit = {},
        onStatus: (String) -> Unit = {},
        onError: (String) -> Unit = {}
    ): Boolean {
        val target = apkUrl.trim()
        if (target.isEmpty()) {
            onError("No APK download link found for this release.")
            return false
        }

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O &&
            !context.packageManager.canRequestPackageInstalls()
        ) {
            val settingsIntent = Intent(
                Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                Uri.parse("package:${context.packageName}")
            ).apply {
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            runCatching { context.startActivity(settingsIntent) }
            onError("Please allow 'Install unknown apps' for Sukhad Yatra, then tap Update again.")
            return false
        }

        var currentUrl = target
        var conn: HttpURLConnection? = null
        return try {
            onStatus("Connecting to GitHub…")
            var redirects = 0
            while (redirects < 6) {
                conn = (URL(currentUrl).openConnection() as HttpURLConnection).apply {
                    instanceFollowRedirects = false
                    requestMethod = "GET"
                    connectTimeout = 15_000
                    readTimeout = 30_000
                    setRequestProperty("User-Agent", "JourneyOptimizer-Android")
                }
                val code = conn.responseCode
                if (code in 301..308) {
                    val loc = conn.getHeaderField("Location")?.trim().orEmpty()
                    conn.disconnect()
                    if (loc.isEmpty()) throw IllegalStateException("Redirect missing Location header.")
                    currentUrl = loc
                    redirects++
                    continue
                }
                if (code !in 200..299) {
                    throw IllegalStateException("Download failed (HTTP $code).")
                }
                break
            }
            val activeConn = conn ?: throw IllegalStateException("Unable to open download connection.")
            val totalBytes = activeConn.contentLengthLong
            val updatesDir = File(context.cacheDir, "updates").apply { mkdirs() }
            val apkFile = File(updatesDir, "sukhad-yatra-update.apk")
            if (apkFile.exists()) apkFile.delete()

            onStatus("Downloading update…")
            activeConn.inputStream.use { input ->
                FileOutputStream(apkFile).use { output ->
                    val buf = ByteArray(16 * 1024)
                    var downloaded = 0L
                    var lastPct = -1
                    while (true) {
                        val read = input.read(buf)
                        if (read <= 0) break
                        output.write(buf, 0, read)
                        downloaded += read
                        if (totalBytes > 0L) {
                            val pct = ((downloaded * 100L) / totalBytes).toInt().coerceIn(0, 100)
                            if (pct != lastPct) {
                                lastPct = pct
                                onProgress(pct)
                            }
                        }
                    }
                    output.flush()
                }
            }
            if (apkFile.length() < 10_000L) {
                throw IllegalStateException("Downloaded APK file appears incomplete.")
            }

            onProgress(100)
            onStatus("Opening installer…")
            val uri = FileProvider.getUriForFile(
                context,
                "${context.packageName}.fileprovider",
                apkFile
            )
            val installIntent = Intent(Intent.ACTION_VIEW).apply {
                setDataAndType(uri, "application/vnd.android.package-archive")
                addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            }
            context.startActivity(installIntent)
            true
        } catch (e: Exception) {
            onError(e.message ?: "Update download failed.")
            false
        } finally {
            conn?.disconnect()
        }
    }

    /** Fallback: open the APK download or GitHub Release page in the system browser. */
    fun openInBrowser(context: Context, url: String) {
        val target = url.trim()
        if (target.isEmpty()) return
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(target)).apply {
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        runCatching { context.startActivity(intent) }
    }
}
