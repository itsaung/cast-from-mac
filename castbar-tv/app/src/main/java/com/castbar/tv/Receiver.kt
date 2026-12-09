package com.castbar.tv

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Handler
import android.os.Looper
import fi.iki.elonen.NanoHTTPD
import org.json.JSONObject
import java.security.SecureRandom
import java.util.UUID
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit

class Receiver(val context: Context, val command: (String, JSONObject) -> JSONObject) : NanoHTTPD(9898) {
    val prefs = context.getSharedPreferences("pairing", Context.MODE_PRIVATE)
    val deviceId = prefs.getString("id", null) ?: UUID.randomUUID().toString().also { prefs.edit().putString("id", it).apply() }
    var code = ""; private set
    private var expires = 0L
    private var attempts = 0
    private val main = Handler(Looper.getMainLooper())
    private val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val listener = object : NsdManager.RegistrationListener {
        override fun onServiceRegistered(info: NsdServiceInfo) {}
        override fun onRegistrationFailed(info: NsdServiceInfo, error: Int) {}
        override fun onServiceUnregistered(info: NsdServiceInfo) {}
        override fun onUnregistrationFailed(info: NsdServiceInfo, error: Int) {}
    }
    @Synchronized fun newCode(): String {
        code = (100000 + SecureRandom().nextInt(900000)).toString(); expires = System.currentTimeMillis() + 300000; attempts = 0
        return code
    }
    fun begin() {
        start(SOCKET_READ_TIMEOUT, true)
        nsd.registerService(NsdServiceInfo().apply { serviceName = "Castbar TV"; serviceType = "_castbar._tcp."; port = 9898; setAttribute("id", deviceId) }, NsdManager.PROTOCOL_DNS_SD, listener)
    }
    fun end() { try { nsd.unregisterService(listener) } catch (_: Exception) {}; stop() }
    fun devices(): Map<String, *> = prefs.all.filterKeys { it.startsWith("token:") }
    fun revoke(token: String) { prefs.edit().remove(token).apply() }
    private fun response(status: Response.Status, body: JSONObject) = newFixedLengthResponse(status, "application/json", body.toString())
    override fun serve(session: IHTTPSession): Response {
        try {
            if (session.method == Method.GET && session.uri == "/hello") return response(Response.Status.OK, JSONObject().put("id", deviceId).put("name", "Castbar TV").put("version", 1))
            if (session.headers["content-length"]?.toLongOrNull()?.let { it > 65536 } == true) return response(Response.Status.BAD_REQUEST, JSONObject().put("error", "Request too large"))
            val body = if(session.method == Method.POST) { val files = mutableMapOf<String,String>(); session.parseBody(files); JSONObject(files["postData"] ?: "{}") } else JSONObject()
            if (session.uri == "/pair" && session.method == Method.POST) {
                synchronized(this) {
                    if (++attempts > 5 || System.currentTimeMillis() > expires || code.isEmpty() || body.optString("code") != code) return response(Response.Status.FORBIDDEN, JSONObject().put("error", "Open Pair Mac on TV for a new code"))
                    val token = UUID.randomUUID().toString() + UUID.randomUUID().toString()
                    prefs.edit().putString("token:$token", body.optString("name", "Mac").take(80)).apply(); code = ""; expires = 0
                    return response(Response.Status.OK, JSONObject().put("token", token).put("id", deviceId))
                }
            }
            val token = session.headers["authorization"]?.removePrefix("Bearer ") ?: ""
            if (!prefs.contains("token:$token")) return response(Response.Status.UNAUTHORIZED, JSONObject().put("error", "Pair this Mac in TV Settings"))
            val path = session.uri.removePrefix("/")
            if (!(session.method == Method.GET && path == "status") && !(session.method == Method.POST && path in listOf("load", "control"))) return response(Response.Status.NOT_FOUND, JSONObject())
            val task = FutureTask { command(path, body) }; main.post(task)
            return response(Response.Status.OK, task.get(5, TimeUnit.SECONDS))
        } catch (_: Exception) { return response(Response.Status.BAD_REQUEST, JSONObject().put("error", "Unable to process request")) }
    }
}
