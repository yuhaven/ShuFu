package ai.shufu.app

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import org.json.JSONObject

class SilentAlarmReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION && intent?.action != Intent.ACTION_BOOT_COMPLETED) {
            return
        }
        if (intent.action == Intent.ACTION_BOOT_COMPLETED) {
            val stamp = context.getSharedPreferences(PhoneOperator.PREFS, Context.MODE_PRIVATE)
                .getString(PhoneOperator.KEY_SILENT_AT, null)
                ?: return
            val parts = stamp.split(":")
            if (parts.size != 2) {
                return
            }
            PhoneOperator(context).execute(
                "schedule_silent",
                JSONObject().put("hour", parts[0].toInt()).put("minute", parts[1].toInt()),
            )
            return
        }
        PhoneOperator(context).execute("set_ringer", JSONObject().put("mode", "silent"))
    }

    companion object {
        const val ACTION = "ai.shufu.app.SILENT_ALARM"
    }
}
