/* 用独立时钟检查网页停留、休眠恢复和预警到期。 */
const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/js/public-weather.js'), 'utf8');

test('官方预警和天气分别失效，旧评分及关联提醒一起收起', () => {
    const start = Date.parse('2026-12-31T15:00:00Z');
    const expires = new Date(start + 4000).toISOString();
    let elapsed = 0;
    const weather = {dataset: {weatherUntil: expires}};
    const reminder = {dataset: {weatherUntil: expires}};
    const alert = {dataset: {officialUntil: String(start + 2000)}};
    const secondAlert = {dataset: {officialUntil: String(start + 5000)}};
    const notices = {
        '[data-weather-checked]': {dataset: {weatherChecked: String(start)}},
        '[data-weather-expired]': {hidden: true},
        '[data-official-expired]': {hidden: true},
    };
    const listeners = {};
    const timers = new Map();
    let next = 0;
    const listen = (name, fn) => (listeners[name] ??= []).push(fn);
    const fire = name => listeners[name].forEach(fn => fn());
    vm.runInNewContext(source, {
        window: {addEventListener: listen},
        document: {
            addEventListener: listen,
            querySelector: key => notices[key],
            querySelectorAll: key => key === '[data-weather-until]' ? [weather, reminder] : [alert, secondAlert],
        },
        performance: {now: () => elapsed},
        Date: {parse: Date.parse, now: () => 100},
        setTimeout(fn, ms) {
            timers.set(++next, {fn, ms});
            return next;
        },
        clearTimeout(id) {timers.delete(id);},
    });
    fire('DOMContentLoaded');
    assert.equal([...timers.values()][0].ms, 2000);
    elapsed = 2000;
    [...timers.values()][0].fn();
    assert.equal(alert.hidden, true);
    assert.ok(!secondAlert.hidden && !weather.hidden && !reminder.hidden);
    assert.equal(notices['[data-official-expired]'].hidden, false);
    elapsed = 4001;
    fire('visibilitychange');
    assert.ok(weather.hidden && reminder.hidden);
    assert.equal(notices['[data-weather-expired]'].hidden, false);
    assert.ok(!secondAlert.hidden);
    elapsed = 6000;
    fire('pageshow');
    assert.equal(secondAlert.hidden, true);
    assert.equal(timers.size, 0);
});
