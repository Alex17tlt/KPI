from dotenv import load_dotenv
import os
from slack_bolt import App

load_dotenv()

app = App(token=os.getenv("SLACK_BOT_TOKEN"))

def get_channel_history(channel_id, limit=5):
    response = app.client.conversations_history(
        channel=channel_id,
        limit=limit
    )
    for msg in response["messages"]:
        print(f"{msg.get('user')}: {msg.get('text')}")
        print(msg)

get_channel_history("C09UZ2PT8EQ")
