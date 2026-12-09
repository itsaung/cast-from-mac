package com.castbar.tv

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.content.ContentValues
import org.json.JSONObject

class History(context: Context) : SQLiteOpenHelper(context, "history.db", null, 1) {
    override fun onCreate(db: SQLiteDatabase) { db.execSQL("CREATE TABLE history (id TEXT PRIMARY KEY, data TEXT NOT NULL, played INTEGER NOT NULL)") }
    override fun onUpgrade(db: SQLiteDatabase, old: Int, new: Int) {}
    fun save(item: JSONObject, position: Long, duration: Long) {
        val clean = JSONObject(item.toString()).apply { remove("headers"); put("position", position); put("duration", duration); put("lastPlayed", System.currentTimeMillis()) }
        writableDatabase.insertWithOnConflict("history", null, ContentValues().apply {
            put("id", clean.getString("id")); put("data", clean.toString()); put("played", System.currentTimeMillis())
        }, SQLiteDatabase.CONFLICT_REPLACE)
        writableDatabase.execSQL("DELETE FROM history WHERE id NOT IN (SELECT id FROM history ORDER BY played DESC LIMIT 100)")
    }
    fun list(): List<JSONObject> = readableDatabase.rawQuery("SELECT data FROM history ORDER BY played DESC", null).use { c -> buildList { while(c.moveToNext()) add(JSONObject(c.getString(0))) } }
    fun remove(id: String) { writableDatabase.delete("history", "id=?", arrayOf(id)) }
    fun clear() { writableDatabase.delete("history", null, null) }
}
