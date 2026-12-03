"""Orca customization used by the isolated Files speech verifier."""
import json
import os
import time

from orca.speechdispatcherfactory import SpeechServer
from speechd.client import CallbackType


def observe_files_speech(trace, pcm):
    original = SpeechServer._speak
    sequence = 0

    def append(entry):
        with trace.open('a') as output:
            output.write(json.dumps(entry) + '\n')

    def speak(server, text, *args, **kwargs):
        nonlocal sequence
        if isinstance(text, str) and 'Files' in text and 'callback' not in kwargs:
            sequence += 1
            utterance = [os.getpid(), sequence]
            append(dict(utterance=utterance, text=text))

            def synthesis(event, **_details):
                append(dict(utterance=utterance, event=event, offset=pcm.stat().st_size, at=time.monotonic()))

            kwargs.update(callback=synthesis, event_types=(CallbackType.BEGIN, CallbackType.END, CallbackType.CANCEL))
        return original(server, text, *args, **kwargs)

    SpeechServer._speak = speak
