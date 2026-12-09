package com.castbar.tv

import android.app.Activity
import android.app.AlertDialog
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.view.*
import android.widget.*
import androidx.media3.common.*
import androidx.media3.datasource.DefaultHttpDataSource
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import androidx.media3.ui.PlayerView
import androidx.media3.ui.AspectRatioFrameLayout
import org.json.JSONObject
import java.util.UUID

@androidx.annotation.OptIn(androidx.media3.common.util.UnstableApi::class)
class MainActivity : Activity() {
    private lateinit var player: ExoPlayer
    private lateinit var video: PlayerView
    private lateinit var history: History
    private lateinit var receiver: Receiver
    private lateinit var root: FrameLayout
    private var current: JSONObject? = null
    private var screen = "home"
    private var foreground = false
    private var revealKey = -1
    private val sessionHeaders = mutableMapOf<String, JSONObject>()
    private var focusedId = ""
    private var dialog: AlertDialog? = null
    private var refreshRequest: JSONObject? = null
    private val handler = Handler(Looper.getMainLooper())
    private val prefs by lazy { getSharedPreferences("settings", MODE_PRIVATE) }
    private val tick = object : Runnable { override fun run() { save(); handler.postDelayed(this, 5000) } }
    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        window.decorView.systemUiVisibility = View.SYSTEM_UI_FLAG_FULLSCREEN or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
        history = History(this)
        player = ExoPlayer.Builder(this).build()
        player.setAudioAttributes(AudioAttributes.DEFAULT, true)
        player.setHandleAudioBecomingNoisy(true)
        player.addListener(object : Player.Listener {
            override fun onIsPlayingChanged(playing: Boolean) { if(playing) window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON) else window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON) }
            override fun onPlayerError(error: PlaybackException) { playbackError(error.errorCodeName) }
            override fun onPlaybackStateChanged(state: Int) { if(state == Player.STATE_ENDED) save() }
        })
        receiver = Receiver(this, ::command)
        try { receiver.begin() } catch (_: Exception) { Toast.makeText(this, "Connection unavailable. Reopen Castbar TV.", Toast.LENGTH_LONG).show() }
        home(); handler.post(tick)
    }
    private fun save() { current?.let { if(prefs.getBoolean("history", true)) history.save(it, player.currentPosition, player.duration.coerceAtLeast(0)) } }
    private fun dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()
    private fun base(title: String): LinearLayout {
        screen = if(title == "Settings") "settings" else "home"
        root = FrameLayout(this).apply { background = GradientDrawable(GradientDrawable.Orientation.TL_BR, intArrayOf(Color.rgb(16,34,43), Color.rgb(10,16,28), Color.rgb(10,16,28))) }
        val scroll = ScrollView(this)
        val column = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(dp(48),dp(24),dp(48),dp(30)) }
        scroll.addView(column); root.addView(scroll); setContentView(root)
        column.addView(TextView(this).apply { text = title; textSize = 30f; setTextColor(Color.WHITE); setTypeface(null, Typeface.BOLD); setPadding(0,0,0,14) })
        return column
    }
    private fun label(parent: LinearLayout, text: String) { parent.addView(TextView(this).apply { this.text = text; textSize = 20f; setTextColor(Color.LTGRAY); setPadding(4,14,4,10) }) }
    private fun button(parent: LinearLayout, text: String, action: () -> Unit): Button {
        val b = Button(this).apply {
            this.text = text; textSize = 20f; isAllCaps = false; gravity = Gravity.CENTER_VERTICAL or Gravity.LEFT; setPadding(dp(20),dp(8),dp(20),dp(8))
            setTextColor(Color.WHITE)
            background = tileBackground(false)
            setOnClickListener { action() }
            setOnFocusChangeListener { v, focus -> v.background = GradientDrawable().apply { cornerRadius=12f; setColor(if(focus) Color.rgb(37,111,100) else Color.rgb(26,39,57)); setStroke(if(focus) 4 else 0, Color.rgb(105,241,199)) } }
        }
        parent.addView(b, LinearLayout.LayoutParams(-1, dp(60)).apply { bottomMargin = dp(8) }); return b
    }
    private fun tileBackground(focused: Boolean): GradientDrawable = GradientDrawable().apply {
        cornerRadius = dp(14).toFloat()
        setColor(if(focused) Color.rgb(31,78,76) else Color.rgb(24,39,51))
        setStroke(dp(if(focused) 3 else 1), if(focused) Color.rgb(112,240,202) else Color.rgb(42,60,72))
    }
    private fun textView(value: String, size: Float, color: Int = Color.WHITE) = TextView(this).apply {
        text = value; textSize = size; setTextColor(color)
    }
    private fun home() {
        val col = base("Castbar TV")
        val header = LinearLayout(this).apply { gravity = Gravity.CENTER_VERTICAL; setPadding(0,0,0,dp(12)) }
        header.addView(textView("●  Ready to cast    ·    Your Mac, on the big screen", 15f, Color.rgb(133,207,187)), LinearLayout.LayoutParams(0,-2,1f))
        val settings = Button(this).apply {
            text = "Settings  ›"; textSize = 16f; isAllCaps = false; setTextColor(Color.WHITE); background = tileBackground(false)
            setOnFocusChangeListener { v, focus -> v.background = tileBackground(focus) }
            setOnClickListener { settings() }
        }
        header.addView(settings, LinearLayout.LayoutParams(dp(150),dp(48))); col.addView(header)
        val entries = history.list()
        val unfinished = entries.filter { it.optLong("position") > 10000 && (it.optLong("duration") == 0L || it.optLong("position") < it.optLong("duration") - 10000) }
        var restore: View? = null
        var first: View? = null
        if(entries.isEmpty()) {
            val welcome = LinearLayout(this).apply { orientation=LinearLayout.VERTICAL; background=tileBackground(false); setPadding(dp(30),dp(28),dp(30),dp(28)) }
            welcome.addView(textView("MAKE YOURSELF COMFORTABLE", 12f, Color.rgb(112,240,202)))
            welcome.addView(textView("Something good to watch.", 34f).apply { setPadding(0,dp(14),0,dp(12)); setTypeface(null,Typeface.BOLD) })
            welcome.addView(textView("Send a video or local file from Castbar on your Mac.\nPick up where you left off, right here on your TV.",18f,Color.rgb(170,186,199)))
            button(welcome,"Pair your Mac  →") { settings(); val code=receiver.newCode(); choose("Pairing code: $code\nEnter in Castbar → Pair Castbar TV.",listOf("Done")) {} }.also { first=it }
            col.addView(welcome)
        }
        fun shelf(title: String, subtitle: String, items: List<JSONObject>, compact: Boolean) {
            if(items.isEmpty()) return
            val heading=LinearLayout(this).apply { gravity=Gravity.CENTER_VERTICAL; setPadding(0,dp(12),0,dp(12)) }
            heading.addView(textView(title,22f).apply { setTypeface(null,Typeface.BOLD) })
            heading.addView(textView("    $subtitle",13f,Color.rgb(137,158,175)))
            col.addView(heading)
            val scroll=HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled=false; clipToPadding=false }
            val row=LinearLayout(this).apply { orientation=LinearLayout.HORIZONTAL; setPadding(dp(3),dp(3),dp(3),dp(8)) }
            scroll.addView(row)
            items.forEach { item ->
                val card=LinearLayout(this).apply {
                    orientation=LinearLayout.VERTICAL; isFocusable=true; isClickable=true; background=tileBackground(false)
                    setPadding(dp(20),dp(if(compact) 12 else 16),dp(20),dp(if(compact) 12 else 16))
                    setOnFocusChangeListener { v,focus -> v.background=tileBackground(focus); v.animate().alpha(if(focus) 1f else 0.95f).setDuration(120).start() }
                    setOnClickListener { focusedId=item.getString("id"); reopen(item) }
                }
                val source=if(item.optString("source")=="local") "FROM YOUR MAC" else "ONLINE VIDEO"
                card.addView(textView("▶    $source",11f,Color.rgb(112,240,202)))
                card.addView(textView(item.optString("title"),if(compact) 20f else 24f).apply {
                    setTypeface(null,Typeface.BOLD); maxLines=1; ellipsize=android.text.TextUtils.TruncateAt.END; setPadding(0,dp(if(compact) 8 else 12),0,dp(if(compact) 4 else 8))
                })
                val position=item.optLong("position"); val duration=item.optLong("duration")
                card.addView(textView("${time(position)}  /  ${time(duration)}",14f,Color.rgb(166,187,202)))
                val progress=ProgressBar(this,null,android.R.attr.progressBarStyleHorizontal).apply {
                    max=1000; this.progress=if(duration>0) (position*1000/duration).toInt().coerceIn(0,1000) else 0
                    progressTintList=android.content.res.ColorStateList.valueOf(Color.rgb(112,240,202))
                    progressBackgroundTintList=android.content.res.ColorStateList.valueOf(Color.rgb(50,68,80))
                }
                card.addView(progress,LinearLayout.LayoutParams(-1,dp(4)).apply { topMargin=dp(if(compact) 8 else 14) })
                row.addView(card,LinearLayout.LayoutParams(dp(if(compact) 270 else 350),dp(if(compact) 124 else 140)).apply { rightMargin=dp(16) })
                if(first==null) first=card
                if(item.optString("id")==focusedId && restore==null) restore=card
            }
            col.addView(scroll)
        }
        shelf("Continue watching", "Jump back in", unfinished, false)
        shelf("Recent videos", "${entries.size} saved on this TV", entries, true)
        col.addView(textView("SELECT  Open video     ·     BACK  Go back     ·     Keep Castbar TV open to receive",12f,Color.rgb(119,143,162)).apply { setPadding(0,dp(22),0,0) })
        (restore ?: first ?: settings).requestFocus()
    }
    private fun time(ms: Long): String = "%d:%02d".format(ms/60000, ms/1000%60)
    private fun choose(title: String, choices: List<String>, action: (Int) -> Unit) {
        dialog?.dismiss()
        dialog = AlertDialog.Builder(this).setTitle(title).setItems(choices.toTypedArray()) { _, i -> action(i) }.setNegativeButton("Cancel", null).create()
        dialog?.setOnDismissListener { dialog = null }; dialog?.show()
    }
    private fun reopen(item: JSONObject) {
        val resume = item.optLong("position") > 0 && (item.optLong("duration") == 0L || item.optLong("position") < item.optLong("duration") - 10000)
        val choices = if(resume) listOf("Resume from ${time(item.optLong("position"))}", "Restart", "Remove") else listOf("Play", "Remove")
        choose(item.optString("title"), choices) { i ->
            if(i == choices.lastIndex) { history.remove(item.getString("id")); if(current?.optString("id") == item.optString("id")) current = null; home() }
            else load(item, if(resume && i == 0) item.optLong("position") else 0)
        }
    }
    private fun settings() {
        val col = base("Settings")
        button(col, "‹ Home") { home() }.requestFocus()
        button(col, "Pair Mac") { val code = receiver.newCode(); choose("Pairing code: $code\nValid for 5 minutes. Enter in Castbar → Pair Castbar TV.", listOf("Done")) {} }
        button(col, "Subtitles: ${if(prefs.getBoolean("subtitles", true)) "On" else "Off"}") { prefs.edit().putBoolean("subtitles", !prefs.getBoolean("subtitles", true)).apply(); settings() }
        button(col, "History: ${if(prefs.getBoolean("history", true)) "On" else "Off"}") { save(); prefs.edit().putBoolean("history", !prefs.getBoolean("history", true)).apply(); settings() }
        button(col, "Clear history") { choose("Remove all saved history?", listOf("Clear history")) { history.clear(); current = null; settings() } }
        label(col, "Paired devices")
        receiver.devices().forEach { (key, name) -> button(col, "Forget $name") { choose("Forget $name?", listOf("Forget device")) { receiver.revoke(key); settings() } } }
        label(col, "Local files need your Mac online. Expired streams may need to be sent again.\nVersion 0.1 • Local network connection")
    }
    private fun load(item: JSONObject, position: Long = 0) {
        val uri = android.net.Uri.parse(item.getString("url"))
        require(uri.scheme in listOf("http", "https"))
        save(); refreshRequest = null; current = JSONObject(item.toString()).apply { if(!has("id")) put("id", UUID.randomUUID().toString()) }
        screen = "player"
        focusedId = current!!.getString("id")
        item.optJSONObject("headers")?.let { sessionHeaders[current!!.getString("id")] = it }
        val headers = (item.optJSONObject("headers") ?: sessionHeaders[current!!.getString("id")])?.let { obj -> obj.keys().asSequence().associateWith { obj.getString(it) } } ?: emptyMap()
        val factory = DefaultMediaSourceFactory(this).setDataSourceFactory(DefaultHttpDataSource.Factory().setDefaultRequestProperties(headers).setConnectTimeoutMs(10000).setReadTimeoutMs(15000))
        val media = MediaItem.Builder().setUri(uri).setMediaId(current!!.getString("id")).apply { item.optString("mime").takeIf { it.isNotEmpty() }?.let { setMimeType(it) } }.build()
        video = PlayerView(this).apply { player = this@MainActivity.player; controllerShowTimeoutMs = 4000; setControllerAutoShow(false); setShowBuffering(PlayerView.SHOW_BUFFERING_WHEN_PLAYING); setShowSubtitleButton(false); setShowNextButton(false); setShowPreviousButton(false) }
        root = FrameLayout(this); root.addView(video)
        val tools = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; setPadding(24,0,24,0) }
        for ((name, action) in listOf<Pair<String, () -> Unit>>("Subtitles" to { tracks(C.TRACK_TYPE_TEXT) }, "Audio" to { tracks(C.TRACK_TYPE_AUDIO) }, "Aspect" to { aspect() })) {
            tools.addView(Button(this).apply { text = name; textSize=16f; isAllCaps=false; setTextColor(Color.WHITE); background=tileBackground(false); setOnFocusChangeListener { v,focus -> v.background=tileBackground(focus) }; setOnClickListener { action() } }, LinearLayout.LayoutParams(dp(140),dp(48)).apply { rightMargin=dp(12); topMargin=dp(12) })
        }
        root.addView(tools, FrameLayout.LayoutParams(-2, dp(64), Gravity.TOP or Gravity.CENTER_HORIZONTAL))
        video.setControllerVisibilityListener(PlayerView.ControllerVisibilityListener { visibility -> tools.visibility = visibility })
        setContentView(root); video.requestFocus()
        player.trackSelectionParameters = player.trackSelectionParameters.buildUpon().setTrackTypeDisabled(C.TRACK_TYPE_TEXT, !prefs.getBoolean("subtitles", true)).build()
        player.setMediaSource(factory.createMediaSource(media)); player.prepare(); player.seekTo(position); player.play(); save()
    }
    private fun tracks(type: Int) {
        val options = mutableListOf("Automatic", "Off")
        val overrides = mutableListOf<TrackSelectionOverride>()
        player.currentTracks.groups.filter { it.type == type }.forEach { group -> for(i in 0 until group.length) if(group.isTrackSupported(i)) { val f = group.getTrackFormat(i); options.add(f.label ?: f.language ?: "Track ${options.size - 1}"); overrides.add(TrackSelectionOverride(group.mediaTrackGroup, i)) } }
        choose(if(type == C.TRACK_TYPE_TEXT) "Subtitles" else "Audio", options) { index ->
            player.trackSelectionParameters = player.trackSelectionParameters.buildUpon().clearOverridesOfType(type).setTrackTypeDisabled(type, index == 1).apply { if(index >= 2) setOverrideForType(overrides[index-2]) }.build()
        }
    }
    private fun aspect() { choose("Aspect ratio", listOf("Fit", "Fill", "Zoom")) { video.resizeMode = listOf(AspectRatioFrameLayout.RESIZE_MODE_FIT, AspectRatioFrameLayout.RESIZE_MODE_FILL, AspectRatioFrameLayout.RESIZE_MODE_ZOOM)[it] } }
    private fun playbackError(reason: String) {
        choose("Can't play this video\n$reason\nFor local files, check your Mac. Website links may have expired.", listOf("Retry", "Send again from Mac", "Dismiss")) { index ->
            when(index) { 0 -> current?.let { load(it, player.currentPosition) }; 1 -> { refreshRequest = current?.let { JSONObject(it.toString()).apply { remove("headers"); put("position", player.currentPosition); put("requestId", UUID.randomUUID().toString()) } }; Toast.makeText(this, "Open Castbar on your Mac to send this video again.", Toast.LENGTH_LONG).show(); player.pause(); save(); home() }; else -> { player.pause(); save(); home() } }
        }
    }
    private fun command(path: String, body: JSONObject): JSONObject {
        when(path) {
            "load" -> { check(foreground) { "Open Castbar TV from your launcher" }; dialog?.dismiss(); load(body, body.optLong("position")) }
            "control" -> when(body.optString("action")) {
                "toggle" -> if(player.isPlaying) player.pause() else player.play()
                "play" -> player.play()
                "pause" -> player.pause()
                "stop" -> { player.pause(); save(); home() }
                "seek" -> player.seekTo(body.optLong("position").coerceAtLeast(0))
                "volume" -> { player.volume = body.optDouble("volume", 1.0).toFloat().coerceIn(0f, 1f) }
            }
        }
        return JSONObject().put("position", player.currentPosition).put("duration", player.duration.coerceAtLeast(0)).put("playing", player.isPlaying).put("seekable", player.isCurrentMediaItemSeekable).put("title", current?.optString("title") ?: "").put("refresh", refreshRequest ?: JSONObject.NULL)
    }
    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if(screen != "player" || dialog != null) return super.dispatchKeyEvent(event)
        val key = event.keyCode
        if(event.action == KeyEvent.ACTION_UP && key == revealKey) { revealKey = -1; return true }
        if(key in listOf(KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE, KeyEvent.KEYCODE_MEDIA_PLAY, KeyEvent.KEYCODE_MEDIA_PAUSE)) {
            if(event.action == KeyEvent.ACTION_DOWN && event.repeatCount == 0) { if(key == KeyEvent.KEYCODE_MEDIA_PAUSE || (key == KeyEvent.KEYCODE_MEDIA_PLAY_PAUSE && player.isPlaying)) player.pause() else player.play() }; return true
        }
        if(!video.isControllerFullyVisible && key in listOf(KeyEvent.KEYCODE_DPAD_LEFT, KeyEvent.KEYCODE_DPAD_RIGHT)) {
            if(event.action == KeyEvent.ACTION_DOWN && player.isCurrentMediaItemSeekable) { val delta = if(event.repeatCount > 15) 60000L else if(event.repeatCount > 5) 30000L else 10000L; player.seekTo((player.currentPosition + if(key == KeyEvent.KEYCODE_DPAD_LEFT) -delta else delta).coerceIn(0, player.duration.coerceAtLeast(0))) }; return true
        }
        if(!video.isControllerFullyVisible && key in listOf(KeyEvent.KEYCODE_DPAD_CENTER, KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_DPAD_DOWN)) { if(event.action == KeyEvent.ACTION_DOWN) { revealKey = key; video.showController() }; return true }
        return super.dispatchKeyEvent(event)
    }
    @Deprecated("TV Back behavior") override fun onBackPressed() {
        if(screen == "player") { if(video.isControllerFullyVisible) video.hideController() else { player.pause(); save(); home() } }
        else if(screen == "settings") home() else super.onBackPressed()
    }
    override fun onStart() { super.onStart(); foreground = true }
    override fun onStop() { foreground = false; player.pause(); save(); super.onStop() }
    override fun onDestroy() { handler.removeCallbacksAndMessages(null); receiver.end(); player.release(); history.close(); super.onDestroy() }
}
