# Worklist (MWL) — HIS/RIS → VOXES Router → modalidades

Desde a 1.3.0 o Router mantém uma worklist local e a entrega às modalidades da clínica.

## Fluxos e protocolos

| Fluxo | Protocolo | Onde | Código |
|---|---|---|---|
| Modalidade consulta pedidos | DICOM C-FIND Modality Worklist | mesmo AE/porta do SCP (`4242`) | `app/worklist/service.py` (`handle_find`), `app/worklist/mwl.py` |
| Modalidade informa andamento | DICOM MPPS (N-CREATE / N-SET) | mesmo AE/porta do SCP | `handle_mpps_create/set`, `WorklistStore.apply_mpps` |
| HIS/RIS envia pedidos e pacientes | HL7 v2.x por MLLP (ORM^O01, OMI^O23, OMG^O19, ADT^A08/A31/A28/A40) | porta configurável (padrão `2575`), desligado por padrão | `app/worklist/hl7.py` |
| RIS que já tem worklist DICOM | C-FIND MWL SCU (sincronização periódica) | AE/IP/porta do RIS | `app/worklist/upstream.py` |
| Clínica sem HIS/RIS | cadastro no painel | `127.0.0.1:8765` → Worklist | `/api/worklist/items` |
| Router → HIS/RIS (status) e FHIR R4 | — | **previsto**, não implementado | — |

## Regras

- **Acesso**: só modalidades cadastradas e habilitadas (Calling AE + IP/CIDR) consultam a worklist ou mandam
  MPPS. Muitas usam um AE próprio para a worklist: cadastre-o em Modalidades → "AE da worklist". O C-FIND de
  AE não cadastrado é recusado na associação.
- **O que aparece**: só pedidos `SCHEDULED`. MPPS `IN PROGRESS` → em andamento; `COMPLETED`/`DISCONTINUED`
  → concluído/interrompido. Pedido já realizado não é cancelado nem reagendado por mensagem do HIS/RIS.
- **Chaves**: HL7 usa ORC-3 (filler) ou ORC-2 (placer); a worklist de origem usa accession + SPS ID; manual usa
  o accession. Sem Study Instance UID na origem, o Router gera um e o mantém nas atualizações.
- **Mapeamento HL7** (configurável no painel, formato `SEG-n` ou `SEG-n.c`): accession `OBR-18`, modalidade
  `OBR-24`, AE da estação `OBR-21`, data/hora `OBR-36` (ou `TQ1-7`, `ORC-7.4`, `OBR-7`), UID `ZDS-1`.
  Com segmento `IPC` (OMI), IPC-1/2/3/4/5/9 têm prioridade. Nome PID-5 e médico PV1-8/ORC-12 viram PN DICOM.
- **ORC-1**: `NW`/`XO`/`RL`/`SN` criam ou atualizam; `CA`/`OC`/`HD`/`CR` cancelam; `DC`/`OD`/`DR` interrompem;
  `SC` com ORC-5 `CM`/`IP`/`CA`/`DC` muda o status. Toda mensagem recebe ACK (`AA`, `AE` ou `AR`).
- **Segurança e LGPD**: o receptor HL7 só aceita os IPs/CIDR liberados (sem lista, não liga); o tamanho da
  mensagem é limitado; o conteúdo HL7 não é guardado — `hl7_messages` tem só tipo, ID de controle e resultado.
  Logs nunca levam nome, prontuário ou UIDs. Dados de paciente ficam só em `worklist_items` (ProgramData, ACL).
- **Firewall**: o instalador libera só a `4242`. Ligar o HL7 exige a TI liberar a porta MLLP (Domínio/Privada).
- **Retenção**: pedidos com data agendada mais antiga que `retention_days` (padrão 7) são apagados; metadados
  HL7 após 30 dias.
- **Worklist de origem**: só cancela pedidos que sumiram da origem quando a resposta do C-FIND é completa; RIS
  fora do ar não apaga nada.

## Configuração (`router.json` → `worklist`)

`enabled`, `mpps_enabled`, `retention_days`, `hl7_enabled`, `hl7_bind_host`, `hl7_port`, `hl7_allowed_sources`,
`hl7_max_message_kb`, `hl7_default_station_ae`, `hl7_mapping`, `upstream_enabled`, `upstream_ae_title`,
`upstream_host`, `upstream_port`, `upstream_modality`, `upstream_station_ae`, `upstream_days_ahead`,
`upstream_sync_minutes`. Alterar `enabled`/`mpps_enabled` reinicia o SCP; alterar o HL7 reinicia o receptor.

## Configurar na modalidade

Servidor de worklist: AE do Router (padrão `VOXEL_ROUTER`), IP do computador do Router, porta `4242`.
MPPS: mesmo AE/IP/porta. No Router, cadastre a modalidade com o AE de envio e, se for outro, o AE da worklist.
