// Tests for frontend/src/lib/clientActions/playAudio.ts preemption & stop_audio.
// Verifies C3: same-pulse multi-Beat isolation (never kill Beat 1 when Beat 2
// switches commentary -> final_answer) and RoomView playback state notification.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const playAudioSrc = fs.readFileSync(
    path.join(__dirname, '../src/lib/clientActions/playAudio.ts'),
    'utf8',
);
const compiledPlayAudio = ts.transpileModule(playAudioSrc, {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;

function createHarness() {
    const audioInstances = [];

    class FakeAudio {
        constructor() {
            this._src = '';
            this.preload = '';
            this.paused = true;
            this.duration = 2.0;
            this.currentTime = 0;
            this.readyState = 4;
            this._listeners = new Map();
            this.playCalls = [];
            this.pauseCount = 0;
            audioInstances.push(this);
        }
        get src() {
            return this._src;
        }
        set src(v) {
            this._src = v;
        }
        addEventListener(type, fn) {
            if (!this._listeners.has(type)) this._listeners.set(type, []);
            this._listeners.get(type).push(fn);
        }
        emit(type, ev = {}) {
            for (const fn of this._listeners.get(type) || []) fn(ev);
        }
        play() {
            this.paused = false;
            this.playCalls.push(this._src);
            return Promise.resolve();
        }
        pause() {
            this.paused = true;
            this.pauseCount += 1;
        }
    }

    const fakeWindow = {
        addEventListener() {},
    };

    const customRequire = (spec) => {
        if (spec === '@/lib/clientActionRegistry') {
            return {
                resolveActionValue(ctx, key) {
                    if (!key) return undefined;
                    if (ctx.event.data && ctx.event.data[key] !== undefined) return ctx.event.data[key];
                    if (ctx.metadata && ctx.metadata[key] !== undefined) return ctx.metadata[key];
                    return undefined;
                },
            };
        }
        if (spec === '@/lib/voiceLevelMeter') {
            return {
                attachVoiceLevelMeter() {},
            };
        }
        return require(spec);
    };

    const mod = { exports: {} };
    const fn = new Function(
        'require', 'module', 'exports', 'window', 'Audio', 'Blob', 'URL', 'performance', 'console',
        compiledPlayAudio,
    );
    fn(
        customRequire,
        mod,
        mod.exports,
        fakeWindow,
        FakeAudio,
        class FakeBlob {},
        { createObjectURL: () => 'blob:fake' },
        { now: () => Date.now() },
        { debug() {}, warn() {}, error() {} },
    );

    const makePlayCtx = ({ messageId, pulseId, url, preempt }) => ({
        addonName: 'saiverse-voice-tts',
        action: {
            id: 'auto_play_tts',
            event: 'audio_ready',
            action: 'play_audio',
            source_metadata_key: 'audio_stream_url',
            fallback_metadata_key: 'audio_path',
        },
        event: {
            addon: 'saiverse-voice-tts',
            event: 'audio_ready',
            message_id: messageId,
            data: {
                audio_stream_url: url,
                ...(pulseId !== undefined ? { pulse_id: pulseId } : {}),
                ...(preempt ? { preempt: true } : {}),
            },
        },
        params: {},
        metadata: {},
    });

    const makeStopCtx = ({ messageId, pulseId, reason }) => ({
        addonName: 'saiverse-voice-tts',
        action: {
            id: 'stop_audio',
            event: 'audio_preempt',
            action: 'stop_audio',
        },
        event: {
            addon: 'saiverse-voice-tts',
            event: 'audio_preempt',
            message_id: messageId,
            data: {
                ...(pulseId !== undefined ? { pulse_id: pulseId } : {}),
                ...(reason ? { reason } : {}),
            },
        },
        params: {},
        metadata: {},
    });

    return {
        ...mod.exports,
        getAudio: () => audioInstances[0],
        makePlayCtx,
        makeStopCtx,
    };
}

async function runTests() {
    // Test 1: Same-pulse Beat 1 playing, Beat 2 queued -> stop_audio for Beat 2 MUST NOT cut Beat 1!
    {
        const h = createHarness();
        const settled = [];
        const p1 = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-1', pulseId: 'pulse-1', url: '/stream/msg-1?v=1',
        })).then(() => settled.push('msg-1'));
        const p2c = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', url: '/stream/msg-2?v=commentary',
        })).then(() => settled.push('msg-2-commentary'));

        assert.equal(h.getPlayingAudioMessageId(), 'msg-1');
        await h.stopAudioExecutor(h.makeStopCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', reason: 'phase_final_answer',
        }));

        // Beat 1 must still be playing untouched!
        assert.equal(h.getPlayingAudioMessageId(), 'msg-1');
        assert.equal(h.getAudio().pauseCount, 0);
        // Beat 2 commentary resolved cleanly
        await p2c;
        assert.deepEqual(settled, ['msg-2-commentary']);

        // Beat 2 final_answer arrives with preempt=true -> queues behind Beat 1, then plays when Beat 1 ends
        const p2f = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', url: '/stream/msg-2?v=final', preempt: true,
        })).then(() => settled.push('msg-2-final'));
        assert.equal(h.getPlayingAudioMessageId(), 'msg-1');

        // Finish Beat 1 -> Beat 2 final starts immediately (commentary skipped!)
        h.getAudio().emit('ended');
        await p1;
        assert.equal(h.getPlayingAudioMessageId(), 'msg-2');
        assert.equal(h.getAudio().src, '/stream/msg-2?v=final');

        h.getAudio().emit('ended');
        await p2f;
        assert.equal(h.getPlayingAudioMessageId(), null);
        assert.deepEqual(settled, ['msg-2-commentary', 'msg-1', 'msg-2-final']);
    }

    // Test 2: msg-2 commentary currently playing -> stop_audio stops immediately and notifies null
    {
        const h = createHarness();
        const observed = [];
        h.subscribeAudioPlayback(() => observed.push(h.getPlayingAudioMessageId()));

        const p = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', url: '/stream/msg-2?v=commentary',
        }));
        assert.equal(h.getPlayingAudioMessageId(), 'msg-2');

        await h.stopAudioExecutor(h.makeStopCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', reason: 'phase_final_answer',
        }));
        await p;

        assert.equal(h.getAudio().pauseCount, 1);
        assert.equal(h.getAudio().src, '');
        assert.equal(h.getPlayingAudioMessageId(), null);
        assert.deepEqual(observed, ['msg-2', null]);
    }

    // Test 3: Direct play_audio(preempt=true) while msg-2 commentary is playing cuts msg-2 immediately
    // WITHOUT dropping a subsequent Beat 3 queued after it.
    {
        const h = createHarness();
        const p2c = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', url: '/stream/msg-2?v=commentary',
        }));
        const p3 = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-3', pulseId: 'pulse-1', url: '/stream/msg-3?v=1',
        }));

        const p2f = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', url: '/stream/msg-2?v=final', preempt: true,
        }));
        await p2c;
        // msg-2 final plays NOW (unshifted ahead of msg-3)
        assert.equal(h.getPlayingAudioMessageId(), 'msg-2');
        assert.equal(h.getAudio().src, '/stream/msg-2?v=final');

        h.getAudio().emit('ended');
        await p2f;
        // msg-3 plays next, undisturbed!
        assert.equal(h.getPlayingAudioMessageId(), 'msg-3');
        assert.equal(h.getAudio().src, '/stream/msg-3?v=1');

        h.getAudio().emit('ended');
        await p3;
        assert.equal(h.getPlayingAudioMessageId(), null);
    }

    // Test 4: Different pulse_id still preempts entire old pulse queue
    {
        const h = createHarness();
        const p1 = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-1', pulseId: 'pulse-1', url: '/stream/msg-1?v=1',
        }));
        const p2 = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-2', pulseId: 'pulse-1', url: '/stream/msg-2?v=1',
        }));
        const pNew = h.playAudioExecutor(h.makePlayCtx({
            messageId: 'msg-9', pulseId: 'pulse-2', url: '/stream/msg-9?v=1',
        }));
        await Promise.all([p1, p2]);
        assert.equal(h.getPlayingAudioMessageId(), 'msg-9');
        h.getAudio().emit('ended');
        await pNew;
    }

    console.log('test-play-audio-preempt.cjs: all assertions passed');
}

runTests().catch((err) => {
    console.error(err);
    process.exit(1);
});
