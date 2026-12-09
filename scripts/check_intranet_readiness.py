#!/usr/bin/env python3
"""Offline configuration readiness checks. Does not perform deployment or network calls."""
import argparse,ipaddress,json
from pathlib import Path
from urllib.parse import urlsplit


def check(config):
    blockers=[]
    def require(condition,code):
        if not condition:blockers.append(code)
    require(config.get('profile')=='intranet','INTRANET_PROFILE_REQUIRED')
    network=config.get('network',{});services=config.get('services',{})
    require(network.get('allow_external_model_egress') is False,'EXTERNAL_MODEL_EGRESS_NOT_DISABLED')
    for service,allowed in [('llm_inference','approved_model_hosts'),('dify','approved_dify_hosts')]:
        try:
            u=urlsplit(services.get(service,{}).get('base_url',''));hosts=network.get(allowed,[])
            valid=u.scheme=='https' and bool(u.hostname) and u.hostname in hosts and not (u.username or u.password or u.query or u.fragment)
            try:valid=valid and ipaddress.ip_address(u.hostname).is_private
            except ValueError:pass
            require(valid,service.upper()+'_ENDPOINT_NOT_APPROVED')
        except (ValueError,TypeError):require(False,service.upper()+'_ENDPOINT_INVALID')
    require(services.get('qidian_fetch',{}).get('source_read_only') is True,'READ_ONLY_CAPTURE_REQUIRED')
    require(bool(services.get('dify',{}).get('approved_release')),'DIFY_RELEASE_NOT_PINNED')
    requirements=[('cross_boundary_transport','documented_and_tested'),('master_data','actual_schema_verified'),('business_database','adapter_and_restore_validated'),
                  ('network','runtime_dns_and_firewall_validated'),('security','tls_and_identity_validated'),('security','secret_management_validated'),('security','rbac_and_audit_validated'),
                  ('acceptance','representative_holdout_validated'),('acceptance','capacity_10rps_5s_validated'),('acceptance','backup_restore_validated'),('acceptance','customer_uat_signed')]
    for group,key in requirements:require(config.get(group,{}).get(key) is True,(group+'_'+key).upper())
    for key in ('weights_and_license_verified','text_validated','vision_validated'):require(services.get('llm_inference',{}).get(key) is True,'MODEL_'+key.upper())
    for key in ('automatic_trade_execution','chat_sending','fuzzy_auto_match'):require(config.get('safety',{}).get(key) is False,key.upper()+'_MUST_BE_DISABLED')
    return {'ready':not blockers,'blockers':blockers,'network_calls':0,'scope':'Configuration declarations only; actual signed evidence, endpoint, firewall and recovery validation remain external acceptance requirements.'}


def main():
    p=argparse.ArgumentParser();p.add_argument('--config',type=Path,required=True);p.add_argument('--output',type=Path);args=p.parse_args()
    report=check(json.loads(args.config.read_text()))
    if args.output:args.output.write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps(report,ensure_ascii=False));return 0 if report['ready'] else 2
if __name__=='__main__':raise SystemExit(main())
