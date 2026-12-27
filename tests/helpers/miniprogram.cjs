const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const bindingScript = fs.readFileSync(path.join(__dirname, '../../miniprogram/utils/binding.js'), 'utf8');

function pageDependencies(wx, request) {
  const context = { wx, module: { exports: {} }, require: () => request };
  vm.runInNewContext(bindingScript, context);
  return (name) => {
    if (name === '../../utils/request') return request;
    if (name === '../../utils/binding') return context.module.exports;
    throw new Error(`未知页面依赖 ${name}`);
  };
}

module.exports = { pageDependencies };
