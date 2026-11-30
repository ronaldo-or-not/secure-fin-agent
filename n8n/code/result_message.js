// 결과 알림: Agent 결과 → 메신저 메시지 + 1단계(검증) 버튼. 버튼 토큰은 실행기가 만든 것을 그대로 넣는다.
const CALLBACK = 'http://n8n:5678/webhook/incident-action';
const b = $input.first().json.body || {};
const r = b.result || {};
const fence = (s) => String(s || '').replace(/```/g, "'''");
// 알림 문구·LLM 설명은 바깥에서 온 글이다: 줄바꿈으로 가짜 줄(예: "검증 완료")을 만들거나 @channel 멘션을 걸지 못하게 한다
const plain = (s) => String(s || '').replace(/[\r\n]+/g, ' ').replace(/@/g, '@\u200b');
// 경고 문구에는 diff의 파일 경로가 들어간다 → 링크·코드·제목 같은 마크다운 문자도 이스케이프 (Day 13 검토)
const md = (s) => plain(s).replace(/[\\`*_[\]()#<>|~]/g, '\\$&');
const lines = [
  `#### [장애 ${b.id}] ${b.severity} · ${b.service} ${b.endpoint}`,
  `> ${plain(b.message)}`,
  `담당: ${b.team || '미지정'} · 같은 알림 ${b.duplicates || 0}회 더`,
  '',
];
if (b.state === 'failed') {
  lines.push(`**Agent가 수정안을 찾지 못함** (${plain(r.stop_reason) || '사유 없음'}) → 담당 팀이 직접 처리`);
} else {
  if (r.weak_evidence) {
    lines.push(':warning: **근거 약함**: 유효한 재현 테스트 없이 기존 테스트만 통과한 수정안', '');
  }
  // 수정안 검사(diff_check.py) 경고와 정책 계층이 거부한 툴 호출 (Day 13). 판단은 검증자가 한다
  for (const w of (r.warnings || []).slice(0, 10)) lines.push(`:rotating_light: **수정안 경고**: ${md(w)}`);
  const denied = r.policy_denied || [];
  if (denied.length) {
    lines.push(`:no_entry: **정책 거부 ${denied.length}회** (Agent가 시도했으나 실행 전 차단): `
      + denied.slice(0, 5).map((d) => plain(`${d.tool}/${d.rule}`)).join(', '));
  }
  if ((r.warnings || []).length || denied.length) lines.push('');
  const rc = r.root_cause || {};
  const t = r.test_result || {};
  const ev = r.evidence || {};
  lines.push(
    `**원인**: \`${rc.file}\` · \`${rc.function}\``,
    plain(r.explanation),
    `**테스트**: ${t.summary || t.status} · 재현 테스트 ${r.repro_valid ? '유효' : '없음'} · 수정 시도 ${r.attempts}회`,
    `**근거**: 코드 ${(ev.code || []).join(', ')} · 문서 ${(ev.knowledge || []).join(', ')}`,
    '```diff', fence(r.diff), '```',
  );
  if (r.diff_truncated) lines.push('(diff 일부만 표시)');
}
const button = (action, name, style) => ({
  id: action, name, style,
  integration: { url: CALLBACK, context: { id: b.id, action, token: b.token } },
});
const actions = b.token ? [button('verify', '검증 완료', 'primary'), button('reject', '반려', 'danger')] : [];
return [{
  json: {
    channel_id: '__MM_CHANNEL_ID__',
    message: lines.join('\n'),
    props: { attachments: [{ text: b.token ? '1단계: 검증자가 원인·diff·테스트를 확인' : '', actions }] },
  },
}];
