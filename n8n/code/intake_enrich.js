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
return [{ json: { incident } }];
