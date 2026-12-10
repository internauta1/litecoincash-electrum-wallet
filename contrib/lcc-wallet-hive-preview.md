# Sincronização Hive em perfis normais

## Pré-release 4 para Windows

Na página da versão, descarrega **Electrum-LCC-Windows-x64.exe**, abre-o com
um duplo clique e segue o assistente para criar uma carteira de teste. A
aplicação descarrega e verifica os cabeçalhos e mostra o progresso até à
altura anunciada pelo servidor. Usa o mesmo executável para voltar a abrir
a carteira. O perfil desta edição fica em `%APPDATA%\Electrum-LCC-Preview`.

O teste `windows-download-test` do workflow `builds` descarrega o executável
público da tag, confere o seu SHA-256 e abre a interface gráfica sem
argumentos num perfil sem cabeçalhos. Usa uma carteira fictícia de leitura
para simular o assistente inicial concluído. Compara o último cabeçalho com
o do ElectrumX, reinicia a aplicação e verifica que o histórico foi
descarregado uma única vez. Esta edição mantém as limitações da Preview 3
na recuperação automática de reorganizações Hive.

## Pré-release 3 para Windows

Extrai o ZIP da aplicação e abre `Iniciar Electrum-LCC.cmd`. Este atalho ativa
o arranque rápido num perfil de testes guardado na pasta `test-profile`.
No primeiro arranque com ligação à Internet, a carteira descarrega 336,4 MB
do GitHub e instala os cabeçalhos até ao bloco 4.595.000. A extração precisa
de cerca de 705 MB livres temporariamente, além da aplicação. As aberturas
seguintes reutilizam o perfil. O pacote contém apenas cabeçalhos públicos.

Esta pré-release confia no histórico cujo SHA-256 está fixado no código. A
identidade do bloco de referência foi comparada com Chainz e com uma resposta
`getheaders` da rede Litecoin Cash. O ponto de referência é
`cce510bb7a3e01098b566776b27e436d04807aef64d4ebc6c8ec9106a53730dc`.
O cliente verifica a integridade antes de instalar e aplica as verificações
SPV experimentais aos blocos seguintes. A validação integral de consenso
continua a exigir um nó Litecoin Cash Core. Um perfil que já tem cabeçalhos
mantém o histórico existente. Para reproduzir com o código-fonte, usar
`gui --experimental-hive-sync --lcc-header-snapshot` num perfil de testes vazio.

A opção `--experimental-hive-sync` permite testar a continuação da sincronização em perfis mainnet normais. A carteira pode retomar os cabeçalhos já validados até à altura 1.565.611 e obter as provas Hive antes de acrescentar cada cabeçalho. A opção tem de ser dada no arranque da pré-visualização.

## Ensaio a partir do código-fonte

Usar uma pasta de testes e copiar apenas o prefixo de cabeçalhos que se pretende validar. O daemon consegue testar a sincronização sem abrir uma carteira.

```text
python run_electrum -v=* -D <perfil-de-testes> daemon --experimental-hive-sync
```

A opção usa o seed DNS do Core e, quando disponível, o IP público do servidor ElectrumX na porta P2P Litecoin Cash. O utilizador pode configurar até quatro peers com `--hive-p2p-peer`, incluindo um node Core próprio. A pré-visualização suspende a sincronização Hive quando há um proxy configurado, para respeitar a escolha de rede do utilizador.

## Verificações e limites

O fluxo verifica cada extensão na cadeia selecionada. Os cabeçalhos passam pelas verificações de ancestralidade, tempo mediano, versão, dificuldade e prova de trabalho ou Hive, conforme o caso. A prova Hive inclui a coinbase comprometida pela raiz Merkle, a BCT histórica, a idade e o número de abelhas, o Bee Hash e a assinatura. A âncora BCT é conferida novamente imediatamente antes da gravação. Uma divergência reportada pelo servidor interrompe a sincronização e preserva o histórico local para análise.

A pré-visualização implementa a extensão da cadeia selecionada. A comparação segura de forks por trabalho acumulado e a recuperação de reorganizações na época Hive continuam a ser condições para a ativação padrão. Os checkpoints para instalações novas dependem da comparação com nodes Core independentes e de um manifesto autenticado.

Nos ensaios em Windows, o fluxo do daemon atravessou Hive a partir de uma cópia do ficheiro que estava em 1.565.611, avançou até 1.565.619 e retomou até 1.565.627 após reiniciar. Outro perfil atravessou Hive 1.1 em 1.766.016 e avançou até 1.766.027 após reiniciar. Os cabeçalhos gravados foram comparados com o histórico do laboratório. Um perfil vazio sincronizou e retomou até à altura 4.031. O DNS do seed Core devolveu nome inexistente no ambiente de teste, e a ligação P2P usou o endereço público resolvido a partir do servidor ElectrumX. O ensaio de sincronização na época MinotaurX fica por fazer.

## Antecipação das provas BCT

A versão da pré-release Hive Preview 1 obtém a prova BCT quando chega a vez de validar cada cabeçalho. A otimização inicia até três provas BCT em paralelo assim que os blocos correspondentes chegam por P2P e passam a verificação estrutural. As provas são autenticadas contra cabeçalhos históricos aceites e reutilizadas pela cache existente. A validação de cada bloco continua a verificar a coinbase, a inclusão e a elegibilidade da BCT na cadeia selecionada, o Bee Hash, a assinatura e a dificuldade antes de gravar o cabeçalho.

Ensaios em Windows com 192 cabeçalhos entre 1.645.957 e 1.646.148, dos quais 61 Hive, usando o mesmo ElectrumX e peer P2P. Cada execução usou um perfil descartável e comparou os bytes de todos os cabeçalhos gravados com o histórico de referência.

| Ordem de execução | Hive Preview 1 | Com antecipação BCT |
| --- | ---: | ---: |
| Pré-release seguida da otimização | 75,12 s (2,56 blocos/s) | 34,15 s (5,62 blocos/s) |
| Otimização seguida da pré-release | 73,13 s (2,63 blocos/s) | 14,81 s (12,97 blocos/s) |

Cada ensaio executou 56 pares de pedidos BCT e 61 verificações de elegibilidade. A primeira execução otimizada repetiu um pedido P2P. A comparação mede o ganho neste intervalo e rede. A sincronização inicial até à ponta continua dependente da obtenção de provas ao longo do histórico e o arranque com checkpoints autenticados ainda está por validar.

O daemon Windows avançou de 1.645.956 até 1.646.052 num perfil normal isolado e retomou até 1.646.104 após reiniciar. Os 24 testes LCC passaram em Windows e Ubuntu WSL, incluindo os testes de concorrência limitada, reutilização de provas, isolamento de candidatos divergentes e cancelamento de pedidos.

O benchmark aceita `--wallet-preview` para usar o fluxo experimental dos perfis normais. Comparar a revisão da pré-release `55a49f5e3` com a revisão otimizada através da opção `--checkout`.
