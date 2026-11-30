// 버튼 처리 결과 → Mattermost 응답. 성공하면 같은 메시지의 버튼을 다음 단계로 바꾸고, 실패하면 누른 사람에게만 알린다.
const CALLBACK = 'http://n8n:5678/webhook/incident-action';
const res = $('접수 API 버튼 처리').first().json;
const post = $('원래 메시지 읽기').first().json;
const who = $('콜백 형식 확인').first().json.call.actor_name;
if (res.statusCode !== 200) {
  const detail = (res.body && res.body.detail) || '';
  return [{ json: { ephemeral_text: `처리 안 됨 (${res.statusCode}): ${typeof detail === 'string' ? detail : JSON.stringify(detail)}` } }];
}
const inc = res.body;
const label = {
  awaiting_approval: `:white_check_mark: 검증 완료 (${who}) → 2단계: 책임자 승인 (검증자와 다른 사람)`,
  approved: `:white_check_mark: 승인 (${who}) → 반영은 별도 배포 단계`,
  rejected: `:x: 반려 (${who})`,
}[inc.state] || inc.state;
const prev = ((((post.props || {}).attachments) || [])[0] || {}).text || '';
const log = prev.startsWith('1단계') ? label : `${prev}\n${label}`;
const button = (action, name, style) => ({
  id: action, name, style,
  integration: { url: CALLBACK, context: { id: inc.id, action, token: inc.next_token } },
});
const actions = inc.next_token ? [button('approve', '승인', 'primary'), button('reject', '반려', 'danger')] : [];
return [{ json: { update: { message: post.message, props: { attachments: [{ text: log, actions }] } } } }];
