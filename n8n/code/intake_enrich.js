// 정보 보강: 서비스별 담당 팀·배포 버전 (라우팅 표). 운영자가 n8n 화면에서 바꾼다.
const ROUTING = {
  'fin-service': { team: '결제플랫폼팀', deploy_version: 'v1.4.2' },
};
const FIELDS = ['service', 'error_type', 'endpoint', 'message', 'severity', 'trace_id'];
const alert = $input.first().json.alert;
const incident = {};
for (const k of FIELDS) {
  if (alert[k] !== undefined && alert[k] !== null) incident[k] = alert[k];
}
incident.details = { ...(alert.details || {}), ...(ROUTING[alert.service] || { team: '미지정' }) };
// Day 14: 운영 서비스 알림의 스택 트레이스 끝부분 (Agent가 원인 위치를 찾는 근거). 직전 로그(recent_logs)는 요청 내용이 많아 넣지 않는다
const tb = alert.traceback || incident.details.traceback;   // details로 직접 넣은 것도 같은 길이로 자른다 (검토 지적)
if (tb) incident.details.traceback = String(tb).slice(-1500);
return [{ json: { incident } }];
