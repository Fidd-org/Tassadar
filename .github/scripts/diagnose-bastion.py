import copy,ipaddress,json,os,pathlib,subprocess,tempfile,urllib.request
base='https://api.digitalocean.com/v2'
headers={'Authorization':'Bearer '+os.environ['DIGITALOCEAN_TOKEN'],'Content-Type':'application/json'}
def api(path,data=None):
 req=urllib.request.Request(base+path,headers=headers,data=None if data is None else json.dumps(data).encode(),method='GET' if data is None else 'PUT')
 with urllib.request.urlopen(req,timeout=30) as resp:return json.load(resp)
with urllib.request.urlopen('https://api.ipify.org',timeout=15) as resp:source=str(ipaddress.IPv4Address(resp.read().decode()))+'/32'
fw=api('/firewalls/4eb26dcd-d508-401b-881c-18e198ee3c40')['firewall']
rule={'protocol':'tcp','ports':'22','sources':{'addresses':[source]}}
def body(f):return {k:f[k] for k in ['name','inbound_rules','outbound_rules','droplet_ids','tags']}
original=copy.deepcopy(fw);fw['inbound_rules'].append(rule)
try:
 api('/firewalls/'+fw['id'],body(fw));print('Temporary SSH22 rule restricted to this runner /32 installed',flush=True)
 with tempfile.TemporaryDirectory() as d:
  key=pathlib.Path(d)/'key';key.write_text(os.environ['ANSIBLE_SSH_PRIVATE_KEY'].replace('\r','').rstrip()+'\n');key.chmod(0o600)
  command="sudo -n sh -c 'cloud-init status --long; systemctl status ssh.socket ssh.service --no-pager -l; systemctl cat ssh.socket; ss -lnt; journalctl -u ssh.service -u ssh.socket --no-pager -n 50; tail -n 80 /var/log/cloud-init-output.log'"
  p=subprocess.run(['ssh','-i',str(key),'-o','BatchMode=yes','-o','IdentitiesOnly=yes','-o','StrictHostKeyChecking=accept-new','-o','UserKnownHostsFile='+d+'/known_hosts','-o','ConnectTimeout=15','-p','22','ansible@159.65.204.185',command],text=True,capture_output=True,timeout=90)
  print(p.stdout[-24000:]);print(p.stderr[-2000:]);print('Diagnostic SSH exit:',p.returncode)
finally:
 # Restore the exact previous rules even if SSH or key preparation failed.
 api('/firewalls/'+original['id'],body(original));print('Temporary SSH22 rule removed',flush=True)
