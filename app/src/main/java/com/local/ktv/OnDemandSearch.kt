package com.local.ktv

import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/**
 * Fork-only: the 云点播 tab. Asks the on-demand service (the same host that serves the catalog_url preference)
 * to search YouTube (`GET /api/search?q=&type=youtube`). The service downloads a hit when the song is played and
 * splits the vocals off for the 伴唱 track, so a result is an ordinary network-catalog song for the rest of the app.
 * Kept in its own file so merging upstream only touches the few hook lines in MainActivity.
 */
object OnDemandSearch {
    const val TYPE_YOUTUBE = "youtube"

    /** The service root: the catalog URL without its `/catalog.json` (or last path segment). Null when unset. */
    fun serviceBase(catalogUrl: String?): String? {
        val url = catalogUrl?.trim().orEmpty().substringBefore('?')
        if (url.isEmpty()) return null
        val cut = url.lastIndexOf('/')
        // "http://host:8080/catalog.json" -> "http://host:8080"; "http://host:8080" has no path to cut
        return if (cut > url.indexOf("://") + 2) url.substring(0, cut) else url.trimEnd('/')
    }

    /** Blocking; call off the main thread. Throws with a short message the UI can show. */
    fun search(catalogUrl: String?, token: String?, query: String, limit: Int = 30): List<Song> {
        val base = serviceBase(catalogUrl) ?: throw IllegalStateException("请先设置网络源（曲库地址）")
        val url = "$base/api/search?type=$TYPE_YOUTUBE&limit=$limit&q=" + URLEncoder.encode(query, "UTF-8")
        val body = (URL(url).openConnection() as HttpURLConnection).run {
            connectTimeout = 10_000
            readTimeout = 45_000                       // a live YouTube search takes a few seconds
            if (!token.isNullOrBlank()) setRequestProperty("Authorization", "Bearer ${token.trim()}")
            try {
                val status = responseCode
                if (status == 401) throw IllegalStateException("服务令牌不正确")
                check(status in 200..299) { "HTTP $status" }
                inputStream.buffered().reader(Charsets.UTF_8).use { it.readText() }
            } finally {
                disconnect()
            }
        }
        val root = JSONObject(body)
        val live = root.optJSONObject("live")
        val results = root.optJSONArray("results")
        if ((results == null || results.length() == 0) && live != null) {
            // the source itself failed (yt-dlp missing, sign-in check, ...): say why instead of "no results"
            live.keys().asSequence().map { live.optString(it) }.firstOrNull { it.startsWith("error") }
                ?.let { throw IllegalStateException(it.removePrefix("error:").trim()) }
        }
        return buildList {
            if (results != null) repeat(results.length()) { add(Song.remote(results.getJSONObject(it))) }
        }
    }
}
