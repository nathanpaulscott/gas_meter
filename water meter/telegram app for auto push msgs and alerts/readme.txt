I have setup and registered my aussie sim to telegram, which is like a more flexible version of whats app

So you make a bot to enable to pi to send notifications to

Bot setup instr on the android:
-----------------------------------
Now you create the bot, and then start a private chat with it. You do not manually create a normal chat first.

On your Android:

In Telegram search, find @BotFather — the official Telegram bot-management bot.

1) open the @botFather chat and send: /newbot

2) It asks for a display name.
display name: Water Alarm

3) Then it asks for a username. It must end in bot:
username: nathan_water_alarm_bot

4) BotFather gives you an API token. Treat that like a password; put it in Git.
HTTP API: 8828743642:AAE8KIdVzFWNimaDrDiJjLDcDHQSUNg3jBk

5) Tap/open the link BotFather gives you to your new bot.
link to my bot: http://t.me/nathan_water_alarm_bot

6) Press Start

7) send it any message, e.g.: hello



That last step matters because Telegram bots cannot initiate a private conversation with you until you've contacted the bot first.

Then we need just two things on the Pi:

BOT_TOKEN
CHAT_ID

The token comes from BotFather. We can retrieve the chat_id with one simple API request after you've pressed Start.

So do the BotFather /newbot bit now, press Start on your new bot, then tell me when that's done. Don't send me the token.
------------------------------------------------------------------------




TOKEN=$(cat /home/pi/gasmon/telegram.sec)

curl -s -X POST \
  "https://api.telegram.org/bot${TOKEN}/sendMessage" \
  --data-urlencode "chat_id=YOUR_CHAT_ID" \
  --data-urlencode "text=TEST: Raspberry Pi water monitor alert"