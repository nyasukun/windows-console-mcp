"""Exercise direct voice against an in-browser GPT Live peer, without provider calls."""
import asyncio
from pathlib import Path

from playwright.async_api import async_playwright

MODULE = Path(__file__).resolve().parents[1] / 'web/hermes_screen_voice.js'

# The real browser negotiates audio and data channels with a silent local answerer.
SETUP = """
async () => {
  const {startVoice} = await import('/hermes_screen_voice.js');
  const events = window.events = [];
  const record = type => (...args) => events.push([type, ...args]);
  const abort = window.abort = new AbortController();
  HTMLMediaElement.prototype.play = () => { record('play')(); return Promise.resolve(); };
  const createChannel = RTCPeerConnection.prototype.createDataChannel;
  RTCPeerConnection.prototype.createDataChannel = function(...args) {
    this.addEventListener('track', ({track}) => window.incoming = track);
    return createChannel.apply(this, args);
  };
  const getMic = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async options => window.mic = await getMic(options);
  window.options = {
    signal: abort.signal,
    onSpeech: record('speech'), onText: record('text'), onCaption: record('caption'),
    onStop: record('stop'), onTurn: record('turn'), onFollowup: record('followup'), onError: record('error'),
    async offer(sdp) {
      const remote = window.remote = new RTCPeerConnection();
      remote.ondatachannel = ({channel}) => {
        window.send = event => channel.send(JSON.stringify(event));
        window.say = (delta, extra) => send({type: 'session.input_transcript.delta', delta, ...extra});
        channel.onmessage = ({data}) => record('reply')(JSON.parse(data));
        channel.onopen = () => send({type: 'session.started', session: {id: 'mock'}});
      };
      await remote.setRemoteDescription({type: 'offer', sdp});
      const stream = new AudioContext().createMediaStreamDestination().stream;
      remote.addTrack(stream.getAudioTracks()[0], stream);
      await remote.setLocalDescription(await remote.createAnswer());
      await new Promise(resolve => {
        function check() { if (remote.iceGatheringState === 'complete') resolve(); }
        remote.onicegatheringstatechange = check;
        check();
      });
      return remote.localDescription.sdp;
    }
  };
  window.voice = await startVoice(options);
}
"""


async def check(page):
    await page.route('http://localhost/', lambda r: r.fulfill(content_type='text/html', body=''))
    await page.route('http://localhost/hermes_screen_voice.js', lambda r: r.fulfill(path=MODULE))
    await page.goto('http://localhost/')
    await page.evaluate(SETUP)
    await page.wait_for_function("""async () => [...(await remote.getStats()).values()].some(
      s => s.type === 'inbound-rtp' && s.kind === 'audio' && s.bytesReceived > 0)""")
    assert await page.evaluate("mic.active && incoming.readyState === 'ended'")
    # Use the clock only to skip long gaps *between* utterances.
    await page.clock.install()

    async def finish():
        await page.clock.fast_forward(1800)
        return await page.evaluate('events.splice(0)')

    await page.evaluate("""() => {
      send({type: 'session.delegation.created', delegation: {id: 'one'}});
      say(' ', {end_ms: 100});
      say('左の', {event_id: 'first', end_ms: 100});
      say('左の', {event_id: 'first', end_ms: 100});
      send({type: 'session.output_transcript.delta', delta: 'はい'});
      say('ボタンは？', {end_ms: 100});
    }""")
    await page.wait_for_function("events.some(e => e[1] === '左のボタンは？')")
    assert await finish() == [['speech'], ['text', '左の'], ['text', '左のボタンは？'],
                              ['turn', None, '左のボタンは？', False]]

    # A steady stream of words after a clear request must not keep resetting the delay.
    await page.evaluate("say('press the tab'); say(' key'); say(' and then'); say(' tell me what changed')")
    await page.wait_for_function("events.some(e => e[0] === 'turn')", timeout=800)
    assert (await finish())[-2:] == [
        ['turn', None, 'press the tab key', True], ['followup', 'and then tell me what changed']]

    # Commit during speech. Never replay the action at the end of a trailing phrase.
    for command, tail, followup in [
        ('画面の中央を指して', 'ください。', None),
        ('この画面の中央を丸で囲んで', 'ください。', None),
        ('今の画面を説明して', 'ください。', None),
        ('Tabキーを押して', '、変更点も見て。', '変更点も見て。'),
        ('タブキーを押して。', 'それからフォーカスの場所を教えて。', 'それからフォーカスの場所を教えて。'),
        ('次へボタンをクリックして', 'ね。', None),
        ('次へボタンを一度だけクリックして', '、新しい画面の見出しを教えて', '新しい画面の見出しを教えて'),
        ('設定アイコンを１回タップして', 'ください。', None),
        ('Click the Next button', ' once please.', None),
        ('Click the Next button', ' once and tell me what changed', 'and tell me what changed'),
        ('設定アイコンはどこ？', '丸で囲んで。', '丸で囲んで。'),
        ('Please show me the center of the screen.', ' Thanks.', None),
        ('Please press the Tab key.', ' And tell me what changed.', 'And tell me what changed.'),
        ('Press the tab', ' key. And tell me what changed.', 'And tell me what changed.'),
        ('Click the Next button.', ' Tell me if it worked.', 'Tell me if it worked.'),
        ('What do you see on the screen?', ' Thanks.', None),
        ('Please click the blue Next button', ' please.', None),
    ]:
        await page.evaluate('s => say(s)', command)
        await page.wait_for_function("events.some(e => e[0] === 'turn')", timeout=800)
        await page.evaluate('s => say(s)', tail)
        await page.wait_for_function("s => events.at(-1)[1] === s", arg=command + tail)
        expected = [['speech'], ['text', command], ['turn', None, command, True], ['text', command + tail]]
        if followup:
            expected.append(['followup', followup])
        assert await finish() == expected, command

    # Do not guess the rest of a phrase, or execute uncertain or dangerous partials.
    for command in [
        '次へボタンを', 'ここをクリックして', 'ボタンを押して', '確定ボタンを押して',
        '削除ボタンをクリックして', '次へボタンをクリックしないで', 'もし次へボタンを押して',
        'Click the', 'Please click the button', 'Click this button', 'Click the Delete button',
        'Do not press the Tab key.', 'Click the blue Next button if', 'Click the green button, but only if',
        '次へボタンを押して、もし', 'Press the tab key, after', 'Press the Tab key and do not',
        'Press the Tab key, only when',
    ]:
        await page.evaluate('s => say(s)', command)
        await page.wait_for_function("events.some(e => e[0] === 'text')")
        await page.clock.fast_forward(800)
        assert await page.evaluate('events') == [['speech'], ['text', command]], command
        assert (await finish())[-1] == ['turn', None, command, False]

    # A prompt continuation before the confidence delay can reverse the meaning.
    await page.evaluate("say('次へボタンを押して'); say('ほしくない')")
    await page.wait_for_function("events.at(-1)?.[1] === '次へボタンを押してほしくない'")
    assert (await finish())[-1] == ['turn', None, '次へボタンを押してほしくない', False]

    await page.evaluate("say('Click the blue button.'); say(' Actually, wait.')")
    await page.wait_for_function("events.at(-1)?.[0] === 'stop'", timeout=500)
    assert not any(e[0] == 'turn' for e in await finish())

    # Stop even an already committed turn, before the end of the utterance.
    await page.evaluate("say('次へボタンをクリックして', {end_ms: 1500})")
    await page.wait_for_function("events.some(e => e[0] === 'turn')", timeout=800)
    await page.evaluate("""() => {
      say('やっぱり止め', {end_ms: 2100});
      say('て！', {end_ms: 2100});
    }""")
    await page.wait_for_function("events.some(e => e[0] === 'stop')", timeout=500)
    events = await finish()
    assert [e for e in events if e[0] in ('turn', 'stop')] == [
        ['turn', None, '次へボタンをクリックして', True], ['stop']]

    for stop in ['止めて', 'STOP']:
        await page.evaluate("say('Press the tab key')")
        await page.wait_for_function("events.some(e => e[0] === 'turn')", timeout=800)
        await page.evaluate('s => say(s)', stop)
        await page.wait_for_function("events.at(-1)[0] === 'stop'", timeout=500)
        assert (await finish())[-1] == ['stop']

    # A new stop word can arrive after unfinished follow-up words, without punctuation.
    await page.evaluate("say('Tabキーを押して')")
    await page.wait_for_function("events.some(e => e[0] === 'turn')", timeout=800)
    await page.evaluate("say('くださいそれから'); say('止めて')")
    await page.wait_for_function("events.at(-1)[0] === 'stop'", timeout=500)
    assert (await finish())[-1] == ['stop']

    # Ignore old packets, and interrupt on the correction even without any delegation.
    for command, correction in [('左側のボタンを押して', '違う、右側'),
                                ('設定ボタンを押して', 'いや、左側だった'),
                                ('Tap the right button.', ' Sorry, I meant the left one.'),
                                ('Click the blue button.', ' No, the red one.')]:
        await page.evaluate("""s => {
          say('左を押して', {end_ms: 500});
          say('。');
          say(s);
        }""", command)
        await page.wait_for_function("events.some(e => e[0] === 'turn')", timeout=800)
        await page.evaluate('s => say(s)', correction)
        await page.wait_for_function("events.filter(e => e[0] === 'speech').length === 2", timeout=500)
        assert [e for e in await finish() if e[0] != 'text'] == [
            ['speech'], ['turn', None, command, True], ['speech'], ['turn', None, correction.strip(), False]]

    # Stopping during the confidence delay must also discard the rest of that command.
    await page.evaluate("say('Tabキーを押して')")
    await page.wait_for_function('events.length >= 2')
    await page.evaluate("""() => {
      voice.interrupt();
      send({type: 'session.delegation.created', delegation: {id: 'late'}});
      say('次へボタンを押して');
    }""")
    await page.wait_for_timeout(300)
    assert await finish() == [['speech'], ['text', 'Tabキーを押して']]
    # A new tool delegation can precede its first transcript fragment.
    await page.evaluate("send({type: 'session.delegation.created', delegation: {id: 'two'}})")
    await page.wait_for_timeout(100)
    await page.evaluate("voice.interrupt(); say('Please press Tab')")
    await page.wait_for_timeout(300)
    assert await finish() == []
    await page.evaluate("say('右は')")
    await page.wait_for_function('events.length >= 2')
    await page.evaluate("abort.abort(); voice.close()")
    assert await page.evaluate("mic.getTracks().every(t => t.readyState === 'ended')")
    await page.clock.fast_forward(2000)
    assert await page.evaluate("events.every(e => ['speech','text','reply'].includes(e[0]))")
    assert await page.evaluate("events.filter(e => e[0] === 'reply').every(e => e[1].type === 'session.close')")

    # A permission prompt can outlive the console session which started it.
    stopped = await page.evaluate("""async () => {
      const {startVoice} = await import('/hermes_screen_voice.js');
      const controller = new AbortController();
      const stream = new AudioContext().createMediaStreamDestination().stream;
      let resolve;
      navigator.mediaDevices.getUserMedia = () => new Promise(done => { resolve = done; });
      const pending = startVoice({...options, signal: controller.signal}).catch(e => e.name);
      controller.abort();
      resolve(stream);
      const error = await pending;
      return [error, stream.getTracks()[0].readyState];
    }""")
    assert stopped == ['AbortError', 'ended'], stopped


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel='chrome', args=[
            '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'])
        page = await browser.new_page()
        page.set_default_timeout(5000)
        async with asyncio.timeout(30):
            await check(page)
        await browser.close()
        print('Hermes direct voice, WebRTC, correction, cancellation and microphone cleanup OK')


if __name__ == '__main__':
    asyncio.run(main())
