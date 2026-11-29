# Debug 3 da sincronização Hive SPV

O Debug 3 parte de `4d73bd70843efcaa6c358980a021d4c83354238f`. As melhorias de catchup destinam-se ao laboratório experimental. O modo normal continua a precisar de integração Hive e de uma política de confiança para o arranque automático.

## Alterações

- O prefetch mantém até três ligações P2P por lote ElectrumX. Cada ligação trata um `getdata` de cada vez. O cliente confirma o hash do cabeçalho, o checksum da mensagem e a estrutura do bloco. Um erro fecha a ligação e permite experimentar os restantes peers configurados. O prefetch repete uma vez a altura que falhou e liberta as ligações no fim do lote.
- A janela de prefetch tem seis tarefas. O catchup mantém lotes de até 96 cabeçalhos, verifica a ancestralidade e aceita e grava por ordem. As gravações usam o mecanismo existente de append por cabeçalho.
- A validação estrutural extrai a prova Merkle da coinbase durante o cálculo da raiz do bloco, incluindo blocos com várias transações. A verificação da coinbase volta a calcular o TXID e a verificar a inclusão no cabeçalho candidato. O caminho sem bloco P2P conserva a obtenção de provas via ElectrumX.
- A cache por interface guarda até 256 inclusões BCT e 4 MiB de dados de transação e provas. A consulta usa o TXID, altura e hash do cabeçalho histórico local. Uma substituição desse cabeçalho invalida a entrada. São verificadas em cada bloco a idade, o custo, a contagem das abelhas, a dificuldade e a criptografia Hive.
- As pesquisas de dificuldade Hive usam o cabeçalho que acabaram de ler para determinar se é Hive. As regras de dificuldade e de ativação continuam a receber o contexto histórico da cadeia selecionada.

## Comparação Windows

Comparação ao vivo de 29 de novembro de 2026, com Python 3.12 e os endpoints do laboratório. Cada execução usou um prefixo copiado até 1.565.611 e aceitou 48 cabeçalhos PoW e 48 Hive, entre 1.565.612 e 1.565.707. O benchmark confirmou os bytes de todos os cabeçalhos aceites e reabriu o ficheiro para verificar a altura e o hash finais.

| Métrica | Debug 2 | Debug 3 |
| --- | ---: | ---: |
| Tempo total | 92,82 s | 55,54 s |
| Cabeçalhos por segundo | 1,03 | 1,73 |
| Cabeçalhos Hive por segundo | 0,52 | 0,86 |
| Pedidos `getdata` | 60 | 48 |
| Pedidos `getdata` por segundo | 0,65 | 0,86 |
| Ligações TCP P2P e handshakes concluídos | 60 | 3 |
| Tempo acumulado de ligação TCP | 21,93 s | 0,21 s |
| Tempo acumulado de handshake P2P | 39,95 s | 0,22 s |
| Retries de alturas Hive | 0 | 0 |
| Pedidos ElectrumX | 118 | 57 |
| Tempo acumulado dos pedidos ElectrumX | 87,75 s | 38,55 s |
| Tempo em obtenção e verificação da inclusão BCT | 52,12 s | 31,24 s |
| Verificações de inclusão Merkle BCT | 48 | 28 |
| Elegibilidades BCT verificadas | 48 | 48 |
| Tempo em Bee Hash e assinatura | 0,035 s | 0,022 s |
| Leituras individuais de cabeçalhos | 76.619 | 48.508 |
| Tempo acumulado de leituras | 20,04 s | 22,97 s |
| Tempo de gravação de cabeçalhos | 0,094 s | 0,154 s |
| CPU do processo | 19,45 s | 20,16 s |
| RSS máximo observado nas fronteiras dos lotes | 72,4 MiB | 72,5 MiB |

O tempo total baixou 40%. As fases concorrentes e aninhadas sobrepõem-se, pelo que os tempos acumulados não se somam. As leituras diminuíram 37%, com tempo de leitura e CPU semelhantes ou superiores nesta execução. O resultado mede um único intervalo, num computador e com latência de rede variável. O Debug 2 atingiu o limite de tempo do primeiro lote e descarregou novamente 12 blocos prefetched no lote seguinte.

Das 48 referências BCT, 20 repetiram uma inclusão que já estava em cache. Isso evitou 40 pedidos ElectrumX. A prova de coinbase local evitou mais 20. A outra diferença foi um único pedido adicional de cabeçalhos no Debug 2. Em instalações e épocas diferentes, a reutilização das BCT depende dos blocos em análise.

O primeiro bloco Hive obriga a percorrer o intervalo até ao limite histórico da pesquisa de dificuldade. O arranque a frio também carrega os períodos BIP9. Ambos explicam boa parte das leituras do intervalo medido. Neste ensaio, gravar cada cabeçalho e verificar as assinaturas custou menos de um segundo. Para medir a época MinotaurX é preciso um prefixo autenticado posterior a 2.540.160.

A latência BCT continua a limitar o catchup. A próxima etapa de desempenho é antecipar provas BCT cujos cabeçalhos históricos já foram aceites, agrupar leituras históricas contíguas e medir novamente. O lote ElectrumX e a concorrência têm os mesmos limites do Debug 2. Pedidos `getdata` com várias entradas e concorrência adaptativa devem ser medidos separadamente em redes com vários peers e com resposta parcial.

## Comparação em Ubuntu WSL

O mesmo intervalo e os mesmos endpoints foram testados em Ubuntu 24.04 WSL, com os perfis no filesystem Linux. O Debug 2 demorou 73,97 s e o Debug 3 demorou 29,04 s, uma redução de 61%. A segunda versão processou 3,31 cabeçalhos/s, dos quais 1,65 Hive/s. As ligações P2P passaram de 50 para 3 e os pedidos ElectrumX de 118 para 57. O tempo acumulado na obtenção e verificação de inclusões BCT passou de 46,77 s para 25,11 s. O tempo de CPU passou de 5,77 s para 3,41 s, e o valor máximo de RSS observado nas fronteiras dos lotes foi 74,3 MiB em ambas as execuções. Os dois checkouts gravaram os mesmos 96 cabeçalhos e reabriram na altura esperada. Estes dados caracterizam o WSL local e o intervalo medido. Ainda é necessário medir a época MinotaurX no VPS.

## Reprodução

A ferramenta [lcc-benchmark-catchup.py](lcc-benchmark-catchup.py) usa a lógica de catchup de um checkout escolhido e valida o TLS do servidor. Requer as dependências do checkout e `psutil`. A pasta de trabalho deve existir. A ferramenta lê o ficheiro de origem, cria um perfil descartável por execução e valida os bytes gravados. Usar os mesmos intervalos e endpoints e correr as versões em sequência.

```text
python contrib/lcc-benchmark-catchup.py --checkout <checkout> --headers <ficheiro-de-origem> --work-dir <pasta-de-testes> --start 1565612 --end 1565707 --electrumx <host:porta> --peer <IPv4:porta>
python -m unittest discover -s tests_lcc
```

O teste de perfil vazio em Windows arrancou o daemon normal sem carteiras, cabeçalhos importados ou checkpoint local. Após ser terminado à altura 8.063, reabriu o mesmo perfil isolado e avançou até 8.064. O ensaio de perfil vazio não chegou à época Hive.

Os 11 testes de regressão LCC passaram em Windows e Ubuntu 24.04 WSL. Passaram também os 24 testes gerais de rede, blockchain e SPV em Windows. A seleção adicional de 188 testes de interface, rede, SPV, blockchain e transações teve os mesmos cinco testes falhados e 13 erros nos dois checkouts. O vetor MinotaurX 2.540.194 produziu o mesmo hash com a DLL do Debug 2 em Windows e com a biblioteca Linux compilada do fork Core fixado no build. A verificação DNS e TCP chegou aos endpoints do laboratório. O TLS do ElectrumX foi validado com o bundle CA usado pelo Electrum, após o repositório de confiança padrão de Windows devolver um erro de validade do certificado.

## Checkpoints, confiança e plano de arranque

O Electrum 4.8.3 inclui checkpoints do Bitcoin por intervalos, verifica os blocos históricos pedidos em relação a esses pontos e rejeita forks que os atravessem. Na Litecoin Cash, o ficheiro de checkpoints mainnet está vazio. A validação normal de lotes termina ao chegar ao primeiro Hive. O `checkpoint-core.json` dos laboratórios é uma âncora de testes, acompanhada por um ficheiro de cabeçalhos já existente. [Electrum 4.8.3 blockchain](https://github.com/spesmilo/electrum/blob/4.8.3/electrum/blockchain.py) · [Electrum 4.8.3 interface](https://github.com/spesmilo/electrum/blob/4.8.3/electrum/interface.py)

1. Criar vetores reproduzíveis a partir de dois nodes Litecoin Cash Core independentes. Comparar hashes, chainwork, dificuldade, estado BIP9 e provas Hive nas transições Scrypt, Hive 1.0, Hive 1.1 e MinotaurX. Incluir cadeias alternativas válidas e inválidas. O Core verifica Hive com o bloco, incluindo coinbase, BCT, Bee Hash e idade, e mantém o estado das transações e UTXOs. [Litecoin Cash Core pow.cpp](https://github.com/litecoincash-project/litecoincash/blob/master/src/pow.cpp) · [Litecoin Cash Core validation.cpp](https://github.com/litecoincash-project/litecoincash/blob/master/src/validation.cpp)
2. Validar a seleção de cadeia por trabalho acumulado contra o Core. O V9 demonstra rollback e backup com o ElectrumX configurado, mas o seu tratamento de divergência ainda precisa de seleção comparativa de cadeias candidatas. Rever separadamente compromissos witness, regras contextuais, histórico BCT e os limites do modelo SPV.
3. Definir e rever um manifesto autenticado de cabeçalhos históricos. A versão da carteira fixa a identidade das chaves que autorizam o manifesto. O manifesto fixa rede, altura, hash da âncora, chainwork comparado com o Core e hashes dos segmentos. A carteira deve validar os encadeamentos até à âncora, instalar o ficheiro apenas após a validação e conseguir retomar uma transferência interrompida. Distribuir os mesmos segmentos por fontes substituíveis. A âncora é uma decisão de confiança histórica. Depois dela, a carteira aplica as verificações SPV Hive e de PoW a cada nova extensão e confirma transações pelas suas provas Merkle.
4. Medir a partir de perfis vazios em Windows e Linux e ensaiar DNS, perda de peers, TLS, quedas durante a instalação e reorganizações junto à âncora. A lista mainnet inclui hoje um servidor ElectrumX. Testar servidores ElectrumX independentes e descoberta P2P com mais de uma fonte. Validar novamente o carregamento da DLL MinotaurX no executável Windows distribuído. O Debug 2 disponibiliza um binário para laboratório, e os testes Python deste trabalho usam uma cópia da DLL com dependências MinGW disponíveis. O arranque automático deve avançar para opt-in público só depois destes testes e de revisão do modelo de confiança.

O consenso completo também valida o estado UTXO, os scripts das transações, os limites de peso e compromissos witness. A carteira experimental verifica um subconjunto do consenso através de cabeçalhos e evidência de blocos. A verificação pelos critérios do Core deve preceder uma proposta de ativação pública.
