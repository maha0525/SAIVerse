// Tests for frontend/src/lib/messagePhases.ts (Codex 3-level phase UI, RoomView caption,
// and same-Pulse visual chaining). Pure offline Node test — no browser/backend required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const ts = require('typescript');

const srcPath = path.join(__dirname, '../src/lib/messagePhases.ts');
const compiled = ts.transpileModule(fs.readFileSync(srcPath, 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;
const mod = { exports: {} };
new Function('require', 'module', 'exports', compiled)(require, mod, mod.exports);

const {
    appendStreamingPhaseChunk,
    coerceOutputPhases,
    computePulseChainFlags,
    hasVisibleFinalAnswer,
    sanitizeVisiblePhaseText,
    selectRoomViewCaptionText,
    splitDisplayPhases,
} = mod.exports;

// 1. appendStreamingPhaseChunk ignores boundary "\n" at final_answer transition
{
    let phases = appendStreamingPhaseChunk(undefined, '確認してみるね', 'commentary');
    phases = appendStreamingPhaseChunk(phases, '\n', 'final_answer');
    assert.deepEqual(phases, [{ phase: 'commentary', text: '確認してみるね' }]);

    phases = appendStreamingPhaseChunk(phases, '答えは', 'final_answer');
    phases = appendStreamingPhaseChunk(phases, '42だよ。', 'final_answer');
    assert.deepEqual(phases, [
        { phase: 'commentary', text: '確認してみるね' },
        { phase: 'final_answer', text: '答えは42だよ。' },
    ]);
}

// 2. hasVisibleFinalAnswer guards against /spell prefix and <in_heart>
{
    assert.equal(hasVisibleFinalAnswer(''), false);
    assert.equal(hasVisibleFinalAnswer('   \n  '), false);
    assert.equal(hasVisibleFinalAnswer('/'), false);
    assert.equal(hasVisibleFinalAnswer('/ '), false);
    assert.equal(hasVisibleFinalAnswer('/sp'), false);
    assert.equal(hasVisibleFinalAnswer('/ sp'), false);
    assert.equal(hasVisibleFinalAnswer('/quick_'), false);
    assert.equal(hasVisibleFinalAnswer('`'), false);
    assert.equal(hasVisibleFinalAnswer('`/sp'), false);
    assert.equal(hasVisibleFinalAnswer("/spell name='x' args={}"), false);
    assert.equal(hasVisibleFinalAnswer("/ spell name='x' args={}"), false);
    assert.equal(hasVisibleFinalAnswer('  `/spell name="x" args={}`'), false);
    assert.equal(hasVisibleFinalAnswer("/spell name='x' args={}\n"), false);
    assert.equal(hasVisibleFinalAnswer("/spell name='x' args={}\r\n"), false);
    assert.equal(hasVisibleFinalAnswer("/ spell name='x' args={}\r\n完了"), true);
    assert.equal(hasVisibleFinalAnswer('`/spell name="x" args={"code": "`a`", "intent": "1行目'), false);
    assert.equal(hasVisibleFinalAnswer("`/spell` コマンドで実行できます"), true);
    assert.equal(hasVisibleFinalAnswer("`/spell` と `/quick_spell`"), true);
    assert.equal(hasVisibleFinalAnswer("`/spell name='x' args={}` と `/spell name='y' args={}`"), true);
    assert.equal(hasVisibleFinalAnswer("`/spell name='x' args={...` と書き始めます。"), true);
    assert.equal(hasVisibleFinalAnswer("`/spell name='x' args={}` はこう使います"), true);
    assert.equal(hasVisibleFinalAnswer('<'), false);
    assert.equal(hasVisibleFinalAnswer('<in_heart>secret'), false);
    assert.equal(hasVisibleFinalAnswer('<in_heart>secret</in_heart>'), false);
    assert.equal(hasVisibleFinalAnswer('<in_heart>secret</in_heart>答えだよ'), true);
    assert.equal(hasVisibleFinalAnswer("/spell name='x' args={}\n完了"), true);
    assert.equal(sanitizeVisiblePhaseText('<in_heart>a</in_heart> こんにちは'), 'こんにちは');
}

// 3. splitDisplayPhases across live, transition, completed, and fallback cases
{
    // Live streaming commentary only -> Level 1 open, main area empty until final arrives
    const liveCommentary = splitDisplayPhases(
        [{ phase: 'commentary', text: '調べてるよ' }],
        '調べてるよ',
        true,
    );
    assert.equal(liveCommentary.showWorkBlock, true);
    assert.equal(liveCommentary.isCommentaryLive, true);
    assert.equal(liveCommentary.hasVisibleFinal, false);

    // Live streaming: final_answer starts with unclosed <in_heart> -> stay live, don't collapse yet!
    const liveHiddenFinal = splitDisplayPhases(
        [
            { phase: 'commentary', text: '調べてるよ' },
            { phase: 'final_answer', text: '<in_heart>うーん' },
        ],
        '調べてるよ\n<in_heart>うーん',
        true,
    );
    assert.equal(liveHiddenFinal.isCommentaryLive, true);
    assert.equal(liveHiddenFinal.hasVisibleFinal, false);

    // Live streaming: visible final_answer arrives -> isCommentaryLive flips false (triggers auto-collapse!)
    const liveTransition = splitDisplayPhases(
        [
            { phase: 'commentary', text: '調べてるよ' },
            { phase: 'final_answer', text: '見つかったよ！' },
        ],
        '調べてるよ\n見つかったよ！',
        true,
    );
    assert.equal(liveTransition.showWorkBlock, true);
    assert.equal(liveTransition.isCommentaryLive, false);
    assert.equal(liveTransition.hasVisibleFinal, true);
    assert.equal(liveTransition.visibleMainText, '見つかったよ！');

    // Completed commentary-only -> fail-closed fallback (never blank main area!)
    const completedCommentaryOnly = splitDisplayPhases(
        [{ phase: 'commentary', text: '途中経過だけだった' }],
        '途中経過だけだった',
        false,
    );
    assert.equal(completedCommentaryOnly.showWorkBlock, false);
    assert.equal(completedCommentaryOnly.visibleMainText, '途中経過だけだった');

    // Unlabeled phase mixed with commentary -> fail-closed fallback
    const unlabeled = splitDisplayPhases(
        [
            { phase: 'commentary', text: '経過' },
            { phase: null, text: 'ラベルなし' },
        ],
        '経過\nラベルなし',
        false,
    );
    assert.equal(unlabeled.showWorkBlock, false);
    assert.equal(unlabeled.visibleMainText, '経過\nラベルなし');

    // Coercion validation
    assert.equal(coerceOutputPhases(null), undefined);
    assert.equal(coerceOutputPhases([{ phase: 'commentary', text: '' }]), undefined);
    assert.deepEqual(coerceOutputPhases([{ phase: 'weird', text: 'hi' }]), [{ phase: null, text: 'hi' }]);
}

// 4. selectRoomViewCaptionText across live, audio, and post-audio lingering message
{
    // Live commentary -> immediate caption
    assert.equal(
        selectRoomViewCaptionText({
            _streaming: true,
            content: '確認するね',
            _streamingPhases: [{ phase: 'commentary', text: '確認するね' }],
        }),
        '確認するね',
    );
    // Live transition to final_answer -> immediately switches to final_answer only
    assert.equal(
        selectRoomViewCaptionText({
            _streaming: true,
            content: '確認するね\n答えだよ',
            _streamingPhases: [
                { phase: 'commentary', text: '確認するね' },
                { phase: 'final_answer', text: '答えだよ' },
            ],
        }),
        '答えだよ',
    );
    // Completed / lingering message (3rd branch after audio ends) -> stays on final_answer only!
    assert.equal(
        selectRoomViewCaptionText({
            _streaming: false,
            content: '確認するね\n答えだよ',
            output_phases: [
                { phase: 'commentary', text: '確認するね' },
                { phase: 'final_answer', text: '答えだよ' },
            ],
        }),
        '答えだよ',
    );
}

// 5. computePulseChainFlags: same-pulse beats vs independent utterances vs legacy rows
{
    const msgs = [
        // 3 beats of the same pulse -> chained
        { role: 'assistant', persona_id: 'p1', pulse_id: 'pulse-A' },
        { role: 'assistant', persona_id: 'p1', pulse_id: 'pulse-A' },
        { role: 'assistant', persona_id: 'p1', pulse_id: 'pulse-A' },
        // Same persona, DIFFERENT pulse -> independent!
        { role: 'assistant', persona_id: 'p1', pulse_id: 'pulse-B' },
        // Same persona, legacy DB rows (no pulse_id) -> independent!
        { role: 'assistant', persona_id: 'p1' },
        { role: 'assistant', persona_id: 'p1' },
        // System notice breaks chain even if pulse_id matches around it
        { role: 'assistant', persona_id: 'p1', pulse_id: 'pulse-C' },
        { role: 'host' },
        { role: 'assistant', persona_id: 'p1', pulse_id: 'pulse-C' },
        // Different persona with same pulse_id -> never chained
        { role: 'assistant', persona_id: 'p2', pulse_id: 'pulse-C' },
    ];
    const flags = computePulseChainFlags(msgs);
    assert.deepEqual(flags[0], { samePulseAsPrev: false, samePulseAsNext: true, inPulseChain: true });
    assert.deepEqual(flags[1], { samePulseAsPrev: true, samePulseAsNext: true, inPulseChain: true });
    assert.deepEqual(flags[2], { samePulseAsPrev: true, samePulseAsNext: false, inPulseChain: true });
    // Independent turn (pulse-B)
    assert.deepEqual(flags[3], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
    // Legacy rows without pulse_id
    assert.deepEqual(flags[4], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
    assert.deepEqual(flags[5], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
    // Broken by visible system notice
    assert.deepEqual(flags[6], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
    assert.deepEqual(flags[7], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
    assert.deepEqual(flags[8], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
    // Different persona
    assert.deepEqual(flags[9], { samePulseAsPrev: false, samePulseAsNext: false, inPulseChain: false });
}

console.log('test-message-phases.cjs: all assertions passed');
