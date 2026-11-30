// 접수 흐름: 심각도 필터 + 중복 제거(같은 알림 1분 안에 1회). 운영자가 n8n 화면에서 바꾸는 규칙이다.
// 심각도를 중복 키에 넣는다: 같은 장애가 더 높은 심각도로 다시 오면 접수 API가 심각도를 올릴 수 있게 통과시킨다.
const WINDOW_MS = 60 * 1000;
const ACCEPT = ['critical', 'high', 'medium']; // low·warning은 Agent에 보내지 않는다
const body = $input.first().json.body || {};
const severity = String(body.severity || 'high');
if (!ACCEPT.includes(severity)) {
  return [{ json: { forward: false, reason: `심각도 ${severity}: 접수 안 함` } }];
}
const key = JSON.stringify([
  body.service, body.error_type, severity,
  String(body.endpoint || '').replace(/\/\d+(?=\/|$)/g, '/#'),
  String(body.message || '').replace(/\d+/g, '#'),
]);
const data = $getWorkflowStaticData('global');
data.dedupe = data.dedupe || {};
const now = Date.now();
for (const [k, t] of Object.entries(data.dedupe)) {
  if (now - t >= WINDOW_MS) delete data.dedupe[k];
}
if (data.dedupe[key]) {
  return [{ json: { forward: false, reason: '1분 안에 같은 알림' } }];
}
// 한계: 접수 API 호출이 성공하기 전에 기록한다. API가 실패하면 1분 동안 같은 알림이 다시 와도 걸러진다 (Day 12 검토, 미해결)
data.dedupe[key] = now;
return [{ json: { forward: true, alert: body } }];
