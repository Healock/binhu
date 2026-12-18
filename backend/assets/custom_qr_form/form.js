'use strict';

const title = document.getElementById('title');
const description = document.getElementById('description');
const status = document.getElementById('status');
const refresh = document.getElementById('refresh');
const form = document.getElementById('form');
const fields = document.getElementById('fields');
const submit = document.getElementById('submit');
const token = location.hash.slice(1);
let version;
let definition;
let submissionKey;
let controls;

function add(parent, tag, text = '') {
  const element = document.createElement(tag);
  element.textContent = text;
  parent.append(element);
  return element;
}

async function post(path, body) {
  const controller = new AbortController();
  const multipart = body instanceof FormData;
  const deadline = setTimeout(() => controller.abort(), multipart ? 120000 : 15000);
  try {
    const response = await fetch(`./custom-form/${path}`, {
      method: 'POST', credentials: 'omit', cache: 'no-store', redirect: 'error',
      headers: multipart ? undefined : { 'Content-Type': 'application/json' }, body: multipart ? body : JSON.stringify(body), signal: controller.signal,
    });
    return { response, result: await response.json() };
  } finally {
    clearTimeout(deadline);
  }
}

function valueFor(field) {
  const { inputs } = controls.get(field.id);
  if (field.type === 'multiple') return inputs.filter(input => input.checked).map(input => input.value);
  if (field.type === 'cascade') return inputs.some(input => input.value) ? inputs.map(input => input.value) : [];
  if (field.type === 'photo') return inputs[0].files[0];
  return inputs[0].value;
}

function updateVisibility() {
  for (const field of definition.fields) {
    const { block, inputs } = controls.get(field.id);
    const rule = field.show_when;
    const visible = !rule || (!controls.get(rule.field_id).block.hidden && valueFor(definition.fields.find(source => source.id === rule.field_id)) === rule.equals);
    block.hidden = !visible;
    for (const input of inputs) input.disabled = !visible;
  }
}

function render(schema) {
  document.documentElement.dataset.theme = schema.theme || 'blue';
  title.textContent = schema.title;
  description.textContent = schema.description;
  description.hidden = !schema.description;
  fields.replaceChildren();
  controls = new Map();
  for (const field of schema.fields) {
    const id = `field-input-${field.id}`;
    const helpId = `field-help-${field.id}`;
    const errorId = `field-error-${field.id}`;
    const multiple = field.type === 'multiple';
    const block = add(fields, multiple ? 'fieldset' : 'div');
    block.className = 'field';
    const heading = add(block, multiple ? 'legend' : 'div');
    if (!multiple) heading.className = 'field-heading';
    const label = add(heading, multiple ? 'span' : 'label', field.label);
    if (!multiple) label.htmlFor = id;
    if (field.required) add(label, 'span', ' *').setAttribute('aria-hidden', 'true');
    if (field.help) {
      const hint = add(heading, 'details');
      hint.className = 'field-hint';
      add(hint, 'summary', '?').setAttribute('aria-label', `${field.label}填写说明`);
      const help = add(hint, 'p', field.help);
      help.className = 'field-help';
      help.id = helpId;
    }
    const error = add(block, 'p');
    error.id = errorId;
    error.hidden = true;
    error.setAttribute('role', 'alert');
    let inputs;
    if (multiple) {
      const choices = add(block, 'div');
      choices.className = 'choices';
      inputs = field.options.map(option => {
        const wrapper = add(choices, 'label');
        const input = add(wrapper, 'input');
        input.type = 'checkbox';
        input.value = option;
        add(wrapper, 'span', option);
        return input;
      });
    } else if (field.type === 'cascade') {
      const parent = add(block, 'select');
      const child = add(block, 'select');
      parent.id = id;
      child.setAttribute('aria-label', `${field.label}第二级`);
      parent.required = child.required = field.required;
      add(parent, 'option', '请选择第一级').value = '';
      for (const group of field.groups) add(parent, 'option', group.label).value = group.label;
      const fillChild = () => {
        child.replaceChildren();
        add(child, 'option', '请选择第二级').value = '';
        for (const option of field.groups.find(group => group.label === parent.value)?.options || []) add(child, 'option', option).value = option;
      };
      parent.addEventListener('change', fillChild);
      fillChild();
      inputs = [parent, child];
    } else {
      const control = add(block, field.type === 'textarea' ? 'textarea' : field.type === 'single' ? 'select' : 'input');
      control.id = id;
      control.required = field.required;
      if (field.type === 'single') {
        add(control, 'option', '请选择').value = '';
        for (const option of field.options) add(control, 'option', option).value = option;
      } else if (field.type === 'photo') {
        control.type = 'file';
        control.accept = 'image/jpeg,image/png,image/webp';
        control.setAttribute('capture', 'environment');
      } else if (field.type === 'date') {
        control.type = 'date';
      } else if (field.type === 'number') {
        control.inputMode = 'decimal';
        control.maxLength = 28;
      } else {
        control.maxLength = field.type === 'textarea' ? 2000 : 200;
      }
      inputs = [control];
    }
    for (const input of inputs) input.setAttribute('aria-describedby', `${errorId}${field.help ? ` ${helpId}` : ''}`);
    controls.set(field.id, { block, inputs, error });
  }
}

async function load() {
  form.hidden = true;
  refresh.hidden = true;
  const previous = definition && controls ? new Map(definition.fields.map(field => [field.id, {
    type: field.type,
    value: controls.get(field.id).block.hidden ? undefined : valueFor(field),
  }])) : new Map();
  status.textContent = '正在加载表单…';
  if (!/^[A-Za-z0-9_-]{43}$/.test(token)) {
    status.textContent = '二维码无效，请重新扫码。';
    return;
  }
  try {
    const { response, result } = await post('schema', { token });
    if (response.status === 404) {
      status.textContent = '表单未发布或已停用，请联系二维码提供方。';
      return;
    }
    if (!response.ok) throw Error();
    version = result.version;
    definition = result.schema;
    submissionKey = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
    render(definition);
    for (const field of definition.fields) {
      const old = previous.get(field.id);
      if (old?.type !== field.type || old.value === undefined || field.type === 'photo') continue;
      const { inputs } = controls.get(field.id);
      if (field.type === 'multiple') {
        for (const input of inputs) input.checked = old.value.includes(input.value);
      } else if (field.type === 'cascade') {
        inputs[0].value = old.value[0] || '';
        inputs[0].dispatchEvent(new Event('change'));
        inputs[1].value = old.value[1] || '';
      } else if (field.type !== 'single' || field.options.includes(old.value)) inputs[0].value = old.value;
    }
    updateVisibility();
    status.textContent = previous.size ? '表单已更新，请核对内容；如有照片，请重新选择。' : '';
    form.hidden = false;
  } catch {
    status.textContent = '暂时无法加载，请稍后重试。';
    refresh.hidden = false;
  }
}

form.addEventListener('change', updateVisibility);
form.addEventListener('submit', async event => {
  event.preventDefault();
  if (submit.disabled) return;
  submit.disabled = true;
  const answers = Object.create(null);
  const photos = new FormData();
  let tooLarge = false;
  for (const field of definition.fields) {
    const { block, inputs, error } = controls.get(field.id);
    error.hidden = true;
    for (const input of inputs) input.removeAttribute('aria-invalid');
    if (block.hidden) continue;
    const value = valueFor(field);
    if (field.type === 'photo') {
      if (value?.size > 10 * 1024 * 1024) {
        error.textContent = '照片不能超过 10 MB';
        error.hidden = false;
        inputs[0].setAttribute('aria-invalid', 'true');
        if (!tooLarge) inputs[0].focus();
        tooLarge = true;
      } else if (value) photos.append(`photo:${field.id}`, value, 'photo');
    } else answers[field.id] = value;
  }
  if (tooLarge) {
    status.textContent = '请调整照片后重新提交。';
    submit.disabled = false;
    return;
  }
  status.textContent = '正在提交…';
  try {
    const payload = { token, version, answers, submission_key: submissionKey };
    const hasPhotos = !photos.keys().next().done;
    if (hasPhotos) photos.append('payload', JSON.stringify(payload));
    const { response, result } = await post('submit', hasPhotos ? photos : payload);
    if (response.ok && result.accepted) {
      form.hidden = true;
      fields.replaceChildren();
      controls.clear();
      status.textContent = definition.completion_message || '提交成功，感谢填报。';
      definition = null;
    } else if (response.status === 409 && result.detail === 'submission_already_received') {
      form.hidden = true;
      fields.replaceChildren();
      controls.clear();
      definition = null;
      status.textContent = '此前的填报已收到，本次修改没有保存。需要更正时请联系二维码提供方。';
    } else if (response.status === 409) {
      status.textContent = '表单已更新，请重新加载，核对填写内容后再提交。';
      form.hidden = true;
      refresh.hidden = false;
    } else if (response.status === 404) {
      status.textContent = '表单已停用，请联系二维码提供方。';
      form.hidden = true;
    } else if (response.status === 422 && result.detail?.fields) {
      status.textContent = '请检查标记的字段后重新提交。';
      let first;
      for (const [id, code] of Object.entries(result.detail.fields)) {
        const field = controls.get(id);
        if (!field) continue;
        field.error.textContent = code === 'required' ? '请填写本项' : '请检查本项格式或长度';
        field.error.hidden = false;
        for (const input of field.inputs) input.setAttribute('aria-invalid', 'true');
        first ??= field.inputs[0];
      }
      first?.focus();
    } else {
      throw Error();
    }
  } catch {
    status.textContent = '未收到提交确认，填写内容仍在，可稍后重试。';
  } finally {
    submit.disabled = false;
  }
});
refresh.addEventListener('click', load);
load();
