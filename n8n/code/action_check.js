// 버튼 콜백 형식 확인. 맞지 않으면 접수 API를 부르지 않는다.
// 누른 사람은 사용자 id로 넘긴다 (이름은 바꿀 수 있어서 '검증자 ≠ 승인자' 판정에 쓰지 않음, Day 12 검토).
// id는 API 주소 경로에 들어간다: 'abc/../../incidents' 같은 값이면 우리 API 토큰으로 다른 API를 부르게 된다.
const b = $input.first().json.body || {};
const c = b.context || {};
const valid = /^[0-9a-f]{12}$/.test(String(c.id))
  && ['verify', 'approve', 'reject'].includes(c.action)
  && /^[0-9a-f]{64}$/.test(String(c.token))
  && /^[a-z0-9]{26}$/.test(String(b.post_id))
  && /^[a-z0-9]{26}$/.test(String(b.user_id))
  && typeof b.user_name === 'string' && b.user_name.length > 0 && b.user_name.length <= 64;
if (!valid) return [{ json: { valid: false } }];
return [{
  json: { valid: true, id: c.id, post_id: b.post_id, call: { action: c.action, actor_id: b.user_id, actor_name: b.user_name, token: c.token } },
}];
