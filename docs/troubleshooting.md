# Troubleshooting — VOXEL Router Desktop

Este guia orienta diagnóstico operacional sem apagar estudos, expor credenciais ou registrar dados clínicos em tickets. Sempre anote **Router ID**, versão, horário, código de erro e Study UID sintético/operacional. Preserve `C:\ProgramData\VOXEL\Router` antes de qualquer rollback.

| Sintoma | Verificação segura | Ação inicial |
|---|---|---|
| Interface indisponível | `http://127.0.0.1:8765/health` | Verificar processo/serviço da API e logs locais; não abrir porta administrativa na rede |
| SCP offline | `/health/dicom` e `sc query VOXELRouterEngine` | Confirmar porta configurada, listener e conflito de porta; reiniciar a Engine de forma controlada |
| Orthanc offline | `/health/orthanc` e serviço Orthanc | Consultar logs do Orthanc, armazenamento e configuração local; não apagar índice ou storage |
| Cloud indisponível | `/health/cloud`, DNS e rota ao destino | Manter fila; validar TLS/AE Title/porta; não reenviar manualmente em massa sem causa conhecida |
| Fila em retry | Tela Fila e `queue_attempts` | Examinar código do último erro, restaurar destino e permitir retry controlado |
| Disco crítico | Dashboard de storage | Ampliar capacidade ou aplicar retenção aprovada apenas a estudos validados |
| Login negado | Auditoria e hora do host | Usar mensagem genérica; aguardar janela de bloqueio ou seguir procedimento administrativo aprovado |

## DICOM SCP sem associação

Confirme se a modalidade usa o AE Title local correto, padrão `VOXEL_ROUTER`, e porta TCP configurada, padrão `4242`. Valide `C-ECHO` antes de C-STORE. Revise a regra de firewall `VOXEL Router DICOM SCP` e assegure que ela se aplica só aos perfis Domínio e Privada. Se a rede da clínica estiver como Pública, a regra não vale: altere o perfil da rede (o diagnóstico de instalação avisa). Não abra a porta da API de administração, que deve permanecer em loopback.

Se a associação chega, mas C-STORE falha, revise o código de retorno DICOM e os logs das categorias `DICOM` e `ORTHANC`. UIDs inválidos, arquivo corrompido ou Orthanc indisponível devem impedir a confirmação indevida. Preserve o objeto original e não altere sua codificação manualmente.

### Modalidade cadastrada, C-ECHO funciona, mas o envio é recusado

O C-ECHO é respondido para qualquer origem (diagnóstico); só o C-STORE exige modalidade habilitada com o
**Calling AE** e o IP cadastrados. Muitos equipamentos usam AEs diferentes por serviço (ex.: estação
`OEM_Station`, envio `OEM_StoreSCU`, worklist `OEM_WorklistSCU`). O AE a cadastrar é o do **envio**.

Em Modalidades → "Últimas recusas", uma recusa de um IP já cadastrado com outro AE mostra
"Este IP está cadastrado em X com AE ...": use **USAR ESTE AE EM X** para corrigir o cadastro (auditado como
`UPDATE_MODALITY`, `origem=aprendizado`). Recusas com "Called AE incorreto" não se resolvem cadastrando a origem:
o equipamento precisa chamar o AE do Router (padrão `VOXEL_ROUTER`). Desde a 1.3.0 o Router também atende worklist
(MWL) e MPPS no mesmo AE e porta: aponte a worklist do equipamento para o Router e cadastre o "AE da worklist" na
modalidade (ver `docs/worklist.md`), ou mantenha a worklist apontada para o RIS.

### "Aguardando a resposta de confirmação de armazenamento" (Storage Commitment)

O equipamento pede confirmação (N-ACTION, Storage Commitment Push Model) depois de enviar as imagens.
A partir da 1.1.2 o Router responde: confirma só as SOP Instances gravadas no Router (banco + arquivo) e
devolve as demais em `FailedSOPSequence` (0x0112). Configuração em Configurações → Confirmação de armazenamento
(`dicom.storage_commitment_enabled`, `dicom.storage_commitment_reply` = `auto` | `same` | `new`).

- `auto` (padrão): devolve o N-EVENT-REPORT na mesma associação; se a modalidade já fechou, abre nova
  associação para o IP de origem, AE e **porta cadastrados** da modalidade (Router no papel SCP).
- Se o histórico mostrar falha em "nova associação", confira a porta da modalidade no cadastro e use
  Configurações → Testes → TESTAR CONFIRMAÇÃO (só negocia; não envia dado).
- O pedido de confirmação exige a mesma autorização do C-STORE (AE + IP cadastrados).

### Router parou de enviar depois de ficar ocioso / "enviado" que não chega ao VOXEL

A partir da 1.1.3:
- **Rotinas supervisionadas:** envio, reconciliação, retenção, Non-DICOM e vigia de conexão são reiniciadas
  se falharem (evento `ENGINE/WORKER_RESTARTED` em Logs; o dashboard mostra o Router em atenção). Itens presos
  em SENDING sem envio em andamento voltam a RETRY em 10 min (`STALE_SENDING`), sem reiniciar o serviço.
- **Vigia de conexão:** C-ECHO a cada `queue.link_check_seconds` (60 s) aos destinos habilitados. Mantém tráfego
  no túnel, registra `LINK_DOWN`/`LINK_UP` e, ao voltar, libera na hora os envios em RETRY. Se o serviço do túnel
  `WireGuardTunnel$VOXELVPN` estiver parado com kit aplicado, é iniciado de novo (`VPN_RESTARTED`).
- **Sem suspensão:** enquanto o serviço roda, o Windows não suspende por inatividade (`system.prevent_sleep`).
  Fechar a tampa ou suspender manualmente ainda suspende; desative a economia de energia da placa de rede.
- **Conferência no VOXEL:** depois do C-STORE, o Router consulta o estudo no destino (C-FIND, mesma associação).
  `NOT_FOUND`/`PARTIAL` = o destino aceitou, mas o estudo não aparece ou está incompleto: problema do lado da
  célula/VOXEL PACS (ex.: regra de restrição de recebimento, falha de ingestão). `UNSUPPORTED` = a célula não
  permite C-FIND para o AE de saída do Router (liberar `AllowFind` para esse AE na célula). Pesquisa em
  Fila de transmissão (texto, status, conferência), com DETALHES de cada tentativa e VERIFICAR NO VOXEL.

### Ícone VOXES vermelho ao lado do relógio (ou na aba do navegador)

O ícone fica vermelho quando `GET http://127.0.0.1:8765/api/health` não responde (serviço `VOXELRouter`
parado), quando a recepção DICOM (porta 4242) está desligada ou quando o Orthanc local não responde. A dica
do ícone diz qual dos três. Verifique com `sc query VOXELRouter` e `sc query VOXELOrthanc` e, no painel,
em Dashboard. O ícone continua verde com "VOXEL PACS desconectado" quando só o envio ao VOXEL está fora:
os exames seguem sendo recebidos e ficam na fila. Se o ícone sumiu, abra "Status na bandeja" no menu Iniciar.

## Orthanc indisponível

Verifique primeiro `sc query "VOXEL Orthanc Service"`, o caminho de storage e espaço livre. Confirme que `orthanc.json` foi gerado pela ferramenta do Router e que o serviço HTTP continua limitado ao host local. Credenciais internas do Orthanc ficam no DPAPI; não substitua o arquivo por configuração de exemplo com usuário e senha conhecidos.

Após a recuperação do Orthanc, reinicie somente o serviço afetado ou a Engine conforme procedimento de mudança, então valide `/health/orthanc`, C-ECHO e uma transmissão sintética. A Engine deve reconstruir itens pendentes; não altere registros SQLite diretamente.

## Cloud ou destino DICOM indisponível

O comportamento esperado é `RETRY` com espera crescente e número finito de tentativas. Confirme DNS, conectividade TCP, AE Title chamado, certificação TLS, horário do sistema e se o destino continua habilitado. `CLOUD_UNAVAILABLE` significa que o estudo permanece localmente armazenado; não significa perda de estudo.

Depois de corrigir a conectividade, use **Reenviar** somente no item necessário ou aguarde o retry. Evite cancelar itens sem confirmar que o estudo já existe e foi validado no destino.

## Fila parada ou após reinício

A Engine muda itens `SENDING` para `RETRY` no boot porque não pode provar que uma transmissão interrompida foi concluída. Essa escolha prioriza confiabilidade, podendo gerar novo envio; a deduplicação do destino e as confirmações devem lidar com essa condição. Verifique `queue_attempts`, `transfers` e `system_events` antes de qualquer ação manual.

Quando houver inconsistência entre SQLite e Orthanc, pare novas transmissões, crie backup de `database`, `config` e `certificates`, colete logs e execute o procedimento de reconciliação homologado. Não apague diretórios de objetos para “limpar” a fila.

## Storage crítico

Nos limiares padrão, o Router sinaliza aviso a 70%, crítico a 85% e emergência a 95%. O ajuste desses valores deve ser auditado. A exclusão automática só pode alcançar instâncias pertencentes a estudos `VALIDATED` e depois do período de retenção aprovado. Se for necessário liberar espaço imediatamente, siga o processo clínico-operacional institucional e registre a autorização.

## Coleta de evidência

Anexe somente logs sanitizados de `C:\ProgramData\VOXEL\Router\logs\router.jsonl`, status de serviços, resultados de health checks e metadados operacionais. Remova ou masque qualquer nome de paciente, CPF, endereço, token, cookie, senha, certificado e conteúdo DICOM antes de compartilhar.

## Referências

[1]: https://www.orthanc-server.com/static.php?page=users-manual "Orthanc Book — User Manual"
[2]: https://cheatsheetseries.owasp.org/cheatsheets/Logging_Cheat_Sheet.html "OWASP Logging Cheat Sheet"
[3]: https://www.dicomstandard.org/current/ "DICOM Standard"

## VOXEL VPN

| Status na página VOXEL VPN | Causa provável | Ação |
|---|---|---|
| WIREGUARD AUSENTE | WireGuard for Windows não instalado | Reexecutar o instalador do Router (instala o WireGuard se ausente). |
| AGUARDANDO KIT | Chaves geradas, kit não importado | Enviar a chave pública ao VOXEL e importar o kit recebido. |
| SEM HANDSHAKE | Serviço ativo sem resposta do concentrador | Liberar saída UDP para o endpoint do kit; confirmar com o VOXEL que a chave pública desta máquina foi cadastrada. |
| PARADO | Serviço `WireGuardTunnel$VOXELVPN` parado ou handshake > 10 min | `sc query "WireGuardTunnel$VOXELVPN"`; reaplicar o kit se o serviço não existir. |
| C-ECHO `DESTINATION_UNAVAILABLE` com túnel ATIVO | Porta/host DICOM do kit errados ou célula sem rota | Conferir host `10.200.10.1` e porta do kit; abrir chamado VOXEL com a chave de rota. |
| C-ECHO `DESTINATION_REJECTED` | Called/Calling AE diferentes do cadastrado na célula | Conferir os AEs do kit; o Calling AE vira o AE de saída do Router. |
