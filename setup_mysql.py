import secrets, string, subprocess
pwd = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(20))
sql = "CREATE USER IF NOT EXISTS 'wms_ro'@'%' IDENTIFIED BY '" + pwd + "'; " + \
      "GRANT SELECT ON wms_config.* TO 'wms_ro'@'%'; " + \
      "GRANT SELECT ON wms_logistics.* TO 'wms_ro'@'%'; " + \
      "GRANT SELECT ON wms_order.* TO 'wms_ro'@'%'; " + \
      "GRANT SELECT ON wms_order_history.* TO 'wms_ro'@'%'; " + \
      "GRANT SELECT ON wms_stock.* TO 'wms_ro'@'%'; " + \
      "FLUSH PRIVILEGES;"
res = subprocess.run(['docker', 'exec', '-i', 'wms-private-mysql', 'mysql', '-uroot', '-proot'], input=sql, capture_output=True, text=True)
print('EXIT:', res.returncode)
print('STDOUT:', res.stdout)
print('STDERR:', res.stderr)
if res.returncode == 0:
    env_path = '.env'
    try:
        with open(env_path, 'r', encoding='utf-8') as f:
            lines = f.readlines()
    except FileNotFoundError:
        lines = []
    
    dbs = ['wms_config', 'wms_logistics', 'wms_order', 'wms_order_history', 'wms_stock']
    new_vars = {
        f'WMS_MYSQL_{db.upper()}_DSN': f'mysql+pymysql://wms_ro:{pwd}@127.0.0.1:13306/{db}'
        for db in dbs
    }
    
    updated_keys = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        found = False
        for k in new_vars:
            if stripped.startswith(k + '='):
                new_lines.append(f'{k}={new_vars[k]}\n')
                updated_keys.add(k)
                found = True
                break
        if not found:
            new_lines.append(line)
            
    for k in new_vars:
        if k not in updated_keys:
            new_lines.append(f'{k}={new_vars[k]}\n')
            
    with open(env_path, 'w', encoding='utf-8') as f:
        f.writelines(new_lines)
    print('ENV_UPDATED_SUCCESS')
