package com.local.ktv

import android.util.Log

/**
 * Fork-only: fetch the network catalog (the `catalog_url` preference, e.g. the on-demand
 * service's catalog.json) in the background right after the library is ready.
 *
 * The current home UI has no entry for the network source, so without this the saved URL is
 * never used. Failures are logged and leave the previously cached catalog in place.
 * Kept in its own file so merging upstream only touches one hook line in MainActivity.
 */
object CatalogAutoSync {
    private const val TAG = "CatalogAutoSync"

    /** [onSynced] runs on the calling thread's `post` target, i.e. wherever the caller posts it. */
    fun start(url: String?, library: SongLibrary, onSynced: (Int) -> Unit) {
        val target = url?.trim().orEmpty()
        if (target.isEmpty()) return
        Thread({
            try {
                val array = CatalogClient().fetch(target)
                library.saveRemote(array)
                Log.i(TAG, "catalog synced: ${array.length()} songs from $target")
                onSynced(array.length())
            } catch (e: Exception) {
                Log.w(TAG, "catalog sync failed from $target: ${e.message}")
            }
        }, "catalog-autosync").apply { isDaemon = true }.start()
    }
}
