const test = require('node:test');
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');

const {
  duchangDateKey,
  formatDateTime,
  formatDay,
  freshnessView,
  normalizeBootstrap,
  normalizeCommunity,
  warningStatusText,
} = require('../utils/format');

test('bootstrap 兼容正式天气字段与 reasons', () => {
  const result = normalizeBootstrap({
    available: true,
    fetched_at: '2026-07-17T08:00:00+08:00',
    current: { temperature: 35, weather_condition: '晴', wind_dir: '南风' },
    risk: { score: 72, level: '高风险', reasons: ['高温', '热夜'] },
    forecast: [{ date: '2026-07-18', temperature_max: 36, temperature_min: 28, weather_condition: '多云', risk_score: 70, risk_level: '高风险' }],
    family_reminder: {
      id: 'dc-heat-high-04',
      date: '2026-07-17',
      message: '今天高温，我们一人负责一次联系。',
      follow_up_question: '上午谁先联系？',
    },
  });
  assert.equal(result.current.condition, '晴');
  assert.equal(result.current.wind, '南风');
  assert.equal(result.risk.summary, '高温；热夜');
  assert.equal(result.forecast[0].condition, '多云');
  assert.equal(result.familyReminder.id, 'dc-heat-high-04');
  assert.equal(result.familyReminder.followUpQuestion, '上午谁先联系？');
});

test('不完整天气的未知风险必须保持不可用', () => {
  const result = normalizeBootstrap({
    available: true,
    current: { temperature: 36, humidity: 72 },
    risk: {
      available: false,
      level: '未知',
      score: null,
      summary: '天气快照尚未具备完整风险计算条件',
    },
    actions: [],
  });

  assert.equal(result.current.available, true);
  assert.equal(result.risk.available, false);
  assert.equal(result.risk.label, '风险待更新');
  assert.equal(result.risk.scoreText, '待计算');
});

test('归一化结果不保留未使用的原始大对象镜像', () => {
  const bootstrap = normalizeBootstrap({
    forecast: [{ date: '2026-07-18', temperature_max: 36, provider_payload: { verbose: true } }],
    source_status: { weather: { available: true } },
  });
  const community = normalizeCommunity({
    communities: [{
      name: '测试社区',
      vulnerability_index: 0.42,
      latest_action_summary: { total_people: 12, confirm_rate: 0.5 },
    }],
  });

  assert.equal(Object.hasOwn(bootstrap, 'raw'), false);
  assert.equal(Object.hasOwn(bootstrap.forecast[0], 'source'), false);
  assert.equal(Object.hasOwn(community.communities[0], 'source'), false);
});

test('更新时间优先采用服务端真实抓取时间', () => {
  const view = freshnessView(
    { storedAt: Date.parse('2026-07-17T10:00:00+08:00') },
    { fetchedAt: '2026-07-17T08:00:00+08:00' }
  );
  assert.match(view.updatedText, /08:00/);
});

test('都昌县时间展示不受运行环境时区影响', () => {
  assert.equal(formatDateTime('2026-07-17T00:00:00Z'), '7月17日 08:00');
  assert.equal(formatDateTime('2026-07-17 08:00:00'), '7月17日 08:00');
});

test('预报标签按都昌日期判断今天明天和其他日期', () => {
  const now = '2026-07-18T15:30:00Z';
  assert.equal(formatDay('2026-07-17', 0, now), '7月17日 周五');
  assert.equal(formatDay('2026-07-18', 2, now), '今天');
  assert.equal(formatDay('2026-07-19', 0, now), '明天');
  assert.equal(formatDay('2026-07-20', 1, now), '7月20日 周一');
  assert.equal(formatDay('2026-08-01', 0, '2026-07-31T15:30:00Z'), '明天');
});

test('都昌日期键不受洛杉矶、檀香山或基里蒂马蒂设备时区影响', () => {
  const modulePath = require.resolve('../utils/format');
  const script = `const { duchangDateKey } = require(${JSON.stringify(modulePath)}); process.stdout.write(duchangDateKey('2026-07-18T16:30:00Z'));`;
  ['America/Los_Angeles', 'Pacific/Honolulu', 'Pacific/Kiritimati'].forEach((timezone) => {
    const output = execFileSync(process.execPath, ['-e', script], {
      encoding: 'utf8',
      env: { ...process.env, TZ: timezone },
    });
    assert.equal(output, '2026-07-19');
  });
  assert.equal(duchangDateKey('2026-07-18T15:59:59Z'), '2026-07-18');
  assert.equal(duchangDateKey('2026-07-18T16:00:00Z'), '2026-07-19');
});

test('预警列表为空时区分暂无预警与来源不可用', () => {
  const unavailable = normalizeBootstrap({
    warnings: [],
    source_status: { warnings: { available: false } },
  });
  assert.equal(unavailable.warnings.length, 0);
  assert.equal(unavailable.warningsSourceAvailable, false);
  assert.equal(unavailable.warningsStatusText, '来源暂不可用');

  const noWarnings = normalizeBootstrap({
    warnings: [],
    source_status: { warnings: { available: true } },
  });
  assert.equal(noWarnings.warnings.length, 0);
  assert.equal(noWarnings.warningsSourceAvailable, true);
  assert.equal(noWarnings.warningsStatusText, '这次未查到预警');

  const unknownSource = normalizeBootstrap({ warnings: [] });
  assert.equal(unknownSource.warningsSourceAvailable, false);
  assert.equal(unknownSource.warningsStatusText, '来源暂不可用');
  assert.equal(warningStatusText([{}], true), '1 条预警');
});

test('预警保留发布单位、发布时间和生效时间', () => {
  const result = normalizeBootstrap({
    warnings: [{
      title: '高温黄色预警',
      start_time: '2026-07-17T08:30:00+08:00',
      raw: {
        sender: '都昌县气象台',
        pubTime: '2026-07-17T08:00:00+08:00',
        effectiveTime: '2026-07-17T08:30:00+08:00',
        expireTime: '2026-07-17T20:00:00+08:00',
      },
    }],
  });
  const warning = result.warnings[0];
  assert.equal(warning.issuer, '都昌县气象台');
  assert.equal(warning.issuedAt, '2026-07-17T08:00:00+08:00');
  assert.equal(warning.effectiveAt, '2026-07-17T08:30:00+08:00');
  assert.equal(warning.expiresAt, '2026-07-17T20:00:00+08:00');
  assert.match(warning.issuedText, /08:00/);
  assert.match(warning.effectiveText, /08:30/);
  assert.equal(warning.hasPeriod, true);

  const objectSender = normalizeBootstrap({
    warnings: [{ raw: { sender: { name: '九江市气象台' } } }],
  });
  assert.equal(objectSender.warnings[0].issuer, '九江市气象台');

  const publishedOnly = normalizeBootstrap({
    warnings: [{
      start_time: '2026-07-17T08:00:00+08:00',
      raw: { pubTime: '2026-07-17T08:00:00+08:00' },
    }],
  });
  assert.equal(publishedOnly.warnings[0].issuedText, '7月17日 08:00');
  assert.equal(publishedOnly.warnings[0].effectiveText, '未提供');
});

test('0 到 1 脆弱性指数转换为 0 到 100 显示', () => {
  const result = normalizeCommunity({
    communities: [{ name: '测试社区', vulnerability_index: 0.43 }],
    cooling: [{ name: '社区中心', address_hint: '中心附近', contact_hint: '请联系网格员' }],
  });
  assert.equal(result.communities[0].score, 43);
  assert.equal(result.communities[0].metricLabel, '脆弱性指数');
  assert.equal(result.communities[0].metricKind, 'vulnerability');
  assert.equal(result.communities[0].label, '中等脆弱性');
  assert.equal(result.cooling[0].address, '中心附近');
  assert.equal(result.cooling[0].contactHint, '请联系网格员');
  assert.equal(result.cooling[0].phone, '');
});

test('社区地图只接收完整有效的 GCJ-02 坐标', () => {
  const result = normalizeCommunity({
    communities: [
      {
        id: 1,
        name: '已维护社区',
        vulnerability_index: 0.43,
        latitude: 29.331309,
        longitude: 116.204529,
        coordinate_system: 'GCJ-02',
      },
      {
        id: 2,
        name: '错误坐标系社区',
        latitude: 29.27,
        longitude: 116.2,
        coordinate_system: 'WGS84',
      },
      {
        id: 3,
        name: '坐标越界社区',
        latitude: 129.27,
        longitude: 116.2,
        coordinate_system: 'GCJ-02',
      },
    ],
  });

  assert.equal(result.communities[0].hasCoordinates, true);
  assert.equal(result.communities[0].coordinateSystem, 'GCJ-02');
  assert.equal(result.communities[0].latitude, 29.331309);
  assert.equal(result.communities[0].longitude, 116.204529);
  assert.equal(result.communities[1].hasCoordinates, false);
  assert.equal(result.communities[1].latitude, null);
  assert.equal(result.communities[2].hasCoordinates, false);
  assert.equal(result.communities[2].longitude, null);
});

test('预计发生、发布、生效、结束分别展示，日期不补零，时间保留两位', () => {
  const onsetTime = '2026-07-03T06:07:00+08:00';
  const expireTime = '2026-07-03T11:00:00+08:00';
  const effectiveTime = '2026-07-03T05:30:00+08:00';
  const [onlyOnset, complete, invalid] = normalizeBootstrap({
    warnings: [
      { start_time: onsetTime, raw: { onsetTime, expireTime } },
      { start_time: onsetTime, raw: { onsetTime, effectiveTime, expireTime } },
      { raw: { effectiveTime: expireTime, expireTime: effectiveTime } },
    ],
  }).warnings;
  assert.equal(onlyOnset.onsetText, '7月3日 06:07');
  assert.equal(onlyOnset.issuedText, '未提供');
  assert.equal(onlyOnset.effectiveText, '未提供');
  assert.equal(onlyOnset.hasPeriod, false);
  assert.equal(complete.effectiveText, '7月3日 05:30');
  assert.equal(complete.onsetText, '7月3日 06:07');
  assert.equal(complete.hasPeriod, true);
  assert.equal(invalid.hasPeriod, false);
});


test('天气和预报不能用分数或预警颜色猜出风险等级', () => {
  for (const bad of [
    {}, { level: 'unknown' }, { level: '未知' }, { level: 'lowish' }, { level: ['low'] },
    { level: 'green' }, { level: '高风险', label: '低风险' }, { level: 'low', score: false },
    { level: 'high', score: 110 }, { level: 'low', available: false },
  ]) {
    const risk = { score: 15, ...bad };
    const result = normalizeBootstrap({
      risk, forecast: [risk], actions: [{ id: 'low', title: '仅针对低风险的建议' }],
      family_reminder: { message: '旧提醒' },
    });
    for (const item of [result.risk, result.forecast[0]]) {
      assert.equal(item.available, false);
      assert.equal(item.tone, 'unknown');
      assert.equal(item.score, null);
      assert.equal(item.riskLabel || item.label, '风险待更新');
    }
    assert.deepEqual(result.actions, []);
    assert.equal(result.familyReminder.message, '');
  }
});

test('天气等级按接口四档展示，缺测仍允许中性的家人提醒', () => {
  for (const [level, label, score] of [['low', '低风险', 0], ['medium', '中风险', 43], ['high', '高风险', 72], ['extreme', '极高', 98]]) {
    const result = normalizeBootstrap({ risk: { level, score }, forecast: [{ risk_level: label, risk_score: score }] });
    assert.equal(result.risk.label, label);
    assert.equal(result.forecast[0].riskLabel, label);
    assert.equal(result.risk.score, score);
  }
  const missing = normalizeBootstrap({
    risk: { level: '未知' },
    family_reminder: { template_id: 'dc-risk-unavailable', risk_level: 'unknown', message: '今天方便打个电话吗？' },
  });
  assert.equal(missing.familyReminder.message, '今天方便打个电话吗？');
});
