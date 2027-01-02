package ai.shufu.app

import android.app.AlarmManager
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.media.AudioManager
import android.os.Build
import org.json.JSONObject
import java.util.Calendar

/**
 * On-device phone operator. It reads ringer, silence schedule, and mailbox
 * state from Android, executes an operation, then reads that state again.
 */
class PhoneOperator(private val context: Context) {
    fun observe(): JSONObject {
        val audio = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val notifications = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val prefs = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val silent = audio.ringerMode == AudioManager.RINGER_MODE_SILENT ||
            audio.ringerMode == AudioManager.RINGER_MODE_VIBRATE ||
            notifications.currentInterruptionFilter != NotificationManager.INTERRUPTION_FILTER_ALL
        return JSONObject()
            .put("ringer_mode", audio.ringerMode)
            .put("interruption_filter", notifications.currentInterruptionFilter)
            .put("silent", silent)
            .put("silent_at", prefs.getString(KEY_SILENT_AT, null))
            .put("last_mail_to", prefs.getString(KEY_LAST_MAIL_TO, null))
            .put("last_mail_status", prefs.getString(KEY_LAST_MAIL_STATUS, null))
    }

    fun execute(name: String, arguments: JSONObject): JSONObject {
        when (name) {
            "set_ringer" -> setRinger(arguments.optString("mode"))
            "schedule_silent" -> scheduleSilent(
                arguments.optInt("hour", 23),
                arguments.optInt("minute", 0),
            )
            "send_mail" -> sendMail(
                arguments.optString("to"),
                arguments.optString("subject"),
                arguments.optString("body"),
            )
            "interrupt" -> Unit
            else -> throw IllegalArgumentException("phone operator cannot execute $name")
        }
        return observe()
    }

    private fun setRinger(mode: String) {
        val audio = context.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        val notifications = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        when (mode) {
            "silent" -> {
                audio.ringerMode = AudioManager.RINGER_MODE_SILENT
                if (notifications.isNotificationPolicyAccessGranted) {
                    notifications.setInterruptionFilter(NotificationManager.INTERRUPTION_FILTER_NONE)
                }
            }
            "vibrate" -> audio.ringerMode = AudioManager.RINGER_MODE_VIBRATE
            "normal" -> {
                audio.ringerMode = AudioManager.RINGER_MODE_NORMAL
                if (notifications.isNotificationPolicyAccessGranted) {
                    notifications.setInterruptionFilter(NotificationManager.INTERRUPTION_FILTER_ALL)
                }
            }
            else -> throw IllegalArgumentException("unknown ringer mode: $mode")
        }
    }

    private fun scheduleSilent(hour: Int, minute: Int) {
        require(hour in 0..23 && minute in 0..59) { "silent time is out of range" }
        val stamp = "%02d:%02d".format(hour, minute)
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_SILENT_AT, stamp)
            .apply()
        val alarm = context.getSystemService(Context.ALARM_SERVICE) as AlarmManager
        val intent = Intent(context, SilentAlarmReceiver::class.java).setAction(SilentAlarmReceiver.ACTION)
        val pending = PendingIntent.getBroadcast(
            context,
            REQUEST_SILENT,
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val trigger = Calendar.getInstance().apply {
            set(Calendar.HOUR_OF_DAY, hour)
            set(Calendar.MINUTE, minute)
            set(Calendar.SECOND, 0)
            set(Calendar.MILLISECOND, 0)
            if (timeInMillis <= System.currentTimeMillis()) {
                add(Calendar.DAY_OF_YEAR, 1)
            }
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            alarm.setExactAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, trigger.timeInMillis, pending)
        } else {
            alarm.setExact(AlarmManager.RTC_WAKEUP, trigger.timeInMillis, pending)
        }
    }

    private fun sendMail(to: String, subject: String, body: String) {
        require(to.contains("@")) { "send_mail needs a recipient address" }
        val intent = Intent(Intent.ACTION_SENDTO).apply {
            data = android.net.Uri.parse("mailto:$to")
            putExtra(Intent.EXTRA_SUBJECT, subject)
            putExtra(Intent.EXTRA_TEXT, body)
            addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        }
        context.startActivity(intent)
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .edit()
            .putString(KEY_LAST_MAIL_TO, to)
            .putString(KEY_LAST_MAIL_STATUS, "composer_opened")
            .apply()
    }

    companion object {
        const val PREFS = "shufu_phone_operator"
        const val KEY_SILENT_AT = "silent_at"
        const val KEY_LAST_MAIL_TO = "last_mail_to"
        const val KEY_LAST_MAIL_STATUS = "last_mail_status"
        private const val REQUEST_SILENT = 23
    }
}
