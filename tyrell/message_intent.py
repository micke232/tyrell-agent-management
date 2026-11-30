"""Conversation-only messages never implicitly resume a saved task."""
import re


def quick_reply(text, thread):
    value = ' '.join(text.casefold().strip().rstrip('?.!').split())
    if value in ('hej', 'hejsan', 'hello', 'hi', 'tack', 'thanks', 'test', 'är du där', 'are you there'):
        return 'Jag är här. Inget tidigare arbete har återupptagits.'
    if re.fullmatch(r'(hur (?:går det|ser det ut)(?: nu(?: då)?)?|(?:vad är )?status|what(?: is|\'s) the status|are you done|är du klar)', value):
        steps = thread.get('plan', [])
        completed = sum(s.get('status') == 'completed' for s in steps)
        return ('Status: ' + thread.get('status', {}).get('type', 'unknown')
                + '. Plan: %s/%s klara. ' % (completed, len(steps))
                + (thread.get('activity') or '') + '\nDet här svaret startar inget nytt arbete.')
    return None


CURRENT_MESSAGE = (
    'Treat the current user message as the scope of this turn. Greetings, status requests and '
    'ordinary questions request an answer only; do not resume a previous task, run mutations or '
    'start tools to continue old work. Resume prior work only when the current message requests '
    'continuation or a concrete action. A saved plan is context, not a new execution request.')
