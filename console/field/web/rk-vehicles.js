/* Bind the shared CAS profile dialog to an approved controller, never a browser-provided endpoint. */
(() => {
  const form = $('managed-vehicle-form'), fields = form.elements;
  const device = document.createElement('select');
  device.id = 'managed-rk-device';
  const label = document.createElement('label');
  label.append('控制器编号', device);
  form.querySelector('.managed-form-grid').prepend(label);
  let editing;
  const candidates = s => s.rk_roster.catalog.filter(row => !Object.hasOwn(s.rk_roster.entries,row.id));
  function endpoint() {
    const row = editing.catalog.find(r => r.id === device.value);
    fields.host.value = row?.host || '';
    fields.port.value = row ? row.base + 97 : '';
    fields.host.readOnly = fields.port.readOnly = true;
    fields.port.title = 'RoboKit 状态推送端口';
    fields.vehicle_type.value = '叉车式';
    fields.vehicle_type.disabled = true;
    if (!editing.update) fields.name.value = row?.id || '';
  }
  device.addEventListener('change',endpoint);
  window.rkProfiles = {
    controls(s) {
      const add = $('managed-vehicle-add');
      add.disabled = !s.rk_add || !candidates(s).length;
      add.title = !s.rk_writable ? '当前只读' : !s.rk_add ? '仅在首次载图前增补车辆'
        : !candidates(s).length ? '受信配置中没有备用控制器' : '';
    },
    selection(s,profile) {
      const entry = s.rk_roster.entries[profile?.vehicle_id];
      $('managed-vehicle-edit').disabled = !s.rk_writable || !entry;
      const remove = $('managed-vehicle-remove');
      remove.disabled = !s.rk_writable || !entry || entry.connected || entry.enabled ||
        s.vehicles.length <= 1 || s.field_map_application?.state !== 'unapplied';
      remove.title = remove.disabled ? '仅可在首次载图前移除已退出调度且断开的非最后一辆车' : '';
    },
    prepare(s,profile) {
      editing = {catalog:s.rk_roster.catalog,revision:s.rk_roster.revision,update:!!profile};
      const available = profile ? editing.catalog.filter(r => r.id === profile.vehicle_id) : candidates(s);
      device.replaceChildren(...available.map(r => new Option(r.id+' · '+r.model,r.id)));
      device.disabled = !!profile;
      fields.name.maxLength = 48;
      if (![...fields.brand.options].some(o=>o.value==='未提供')) fields.brand.add(new Option('未提供','未提供'));
      if (!profile?.brand) fields.brand.value='未提供';
      endpoint();
    },
    async save(body) {
      const id=device.value, index=editing.catalog.findIndex(row=>row.id===id);
      if(index<0)throw new Error('请选择受信设备');
      const result=await request('/api/field/roster',{op:editing.update?'edit':'add',id,
        revision:editing.revision,alias:body.name,profile:{brand:body.brand,motor_brand:body.motor_brand,radar_brand:body.radar_brand}});
      if(!Object.hasOwn(result.entries,id))throw new Error('未确认档案更新');
      return {id:index+1};
    },
    remove(profile,revision) {
      return request('/api/field/roster',{op:'remove',id:profile.vehicle_id,revision});
    }
  };
})();
