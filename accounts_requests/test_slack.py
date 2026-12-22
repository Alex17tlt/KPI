from dotenv import load_dotenv
import os
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from accounts_requests_config import *
import db
import llm_methods

load_dotenv()

app = App(token=os.getenv("SLACK_BOT_TOKEN"))

def is_request(text: str) -> bool:

    for i in request_phrases:

        if i.lower() in text.lower():

            print(f"Request is valid, phrase: {i}")
            return True

    # ask llm if this is a valid request
    return llm_methods.is_valid_request(text)



def get_parent_message(channel_id, thread_ts):

    response = app.client.conversations_replies(
        channel=channel_id,
        ts=thread_ts,
        limit=1,
        inclusive=True,
    )
    messages = response.get("messages") or []
    return messages[0] if messages else None


def get_request_for_thread(channel_id, thread_ts):
    """Return the saved request for this thread, or None if the parent is not a valid request."""

    request = db.get_request(channel_id, thread_ts)
    if request is not None:
        return request

    parent = get_parent_message(channel_id, thread_ts)
    if not parent:
        return None

    parent_user = parent.get("user")
    parent_text = parent.get("text") or ""

    if not parent_user or parent_user in worker_ids:
        return None

    if not is_request(parent_text):
        return None

    db.save_request(channel_id, thread_ts, parent_user, parent_text)
    return db.get_request(channel_id, thread_ts)


def get_channel_history(channel_id, limit=1):

    response = app.client.conversations_history(
        channel=channel_id,
        limit=limit
    )
    for msg in response["messages"]:

        user_id = msg.get("user")

        if user_id not in worker_ids:

            print(f"Message from a buyer.")

            message_text = msg.get("text")

            if not is_request(message_text):

                print("Request is invalid.")
            else:

                ts = msg.get("ts")

                # save request to db as new
                db.save_request(channel_id, ts, user_id, message_text)

                print("Saved request to db")


        print(f"{msg.get('user')}: {msg.get('text')}")
        print(msg)

@app.event("message")
def handle_message(event):

    subtype = event.get("subtype")

    if subtype == "message_changed":
        msg = event.get("message", {})
    elif subtype is None:
        msg = event
    else:
        return

    channel_id = event.get("channel")
    user_id = msg.get("user")
    ts = msg.get("ts")
    thread_ts = msg.get("thread_ts")
    is_thread_reply = bool(thread_ts and thread_ts != ts)

    if is_thread_reply:
        print(f"Thread reply (parent ts: {thread_ts})")
        print(f"{user_id}: {msg.get('text')}")
        print(event)

        request = get_request_for_thread(channel_id, thread_ts)

        if request is None:
            print("Thread reply is not associated with a valid request.")
            return
        elif request["resolved_at"] is not None:
            print("Thread reply is associated with a solved request.")
            return
        else:
            print("Thread reply is associated with an open request.")

            if user_id and user_id not in worker_ids:

                print("Message from a buyer.")

                message_text = msg.get("text") or ""

                if not is_request(message_text):

                    print("Request is invalid.")
                else:

                    # save request to db as new
                    db.save_request(channel_id, ts, user_id, message_text)

            print(f"New message: {user_id}: {msg.get('text')}")
            print(event)


if __name__ == "__main__":
    db.init_db()
    get_channel_history("C09UZ2PT8EQ",1)
    # SocketModeHandler(app, os.getenv("SLACK_APP_TOKEN")).start()
