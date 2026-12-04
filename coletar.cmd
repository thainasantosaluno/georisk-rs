@echo off
chcp 65001 > nul
REM ---------------------------------------------------------------------------
REM GeoRisk-RS - coleta local a cada 15 minutos
REM ---------------------------------------------------------------------------
REM Existe porque o GitHub Actions nao honra cron de alta frequencia. Pedindo
REM a cada 15 min ele entrega cerca de 1 hora, medido neste repositorio nos
REM runs 102 a 104, com intervalos de 58 e 69 minutos. Agendamento em
REM repositorio publico e despriorizado sob carga.
REM
REM Roda pelo Agendador do Windows, que e servico do sistema: independe do
REM VS Code, do Claude e de qualquer janela aberta. Com o computador ligado,
REM alimenta o banco local a cada 15 min de verdade.
REM
REM NAO faz commit nem push, de proposito. Quem versiona o snapshot e o
REM workflow do GitHub; se os dois publicassem, disputariam a mesma
REM referencia. Aqui a funcao e manter o banco local fresco para o painel.
REM
REM A opcao --sem-arquivo pula a reescrita dos .csv.gz mensais, binarios e
REM caros de regravar a cada 15 min.
REM
REM chcp 65001 evita acentuacao quebrada no log, porque o Python escreve
REM UTF-8 e o console usa a pagina de codigo ANSI por padrao.
REM ---------------------------------------------------------------------------

cd /d "C:\projetos\georisk-rs"

set "LOG=C:\projetos\georisk-rs\coleta_local.log"

echo.>> "%LOG%"
echo ===== %DATE% %TIME% =====>> "%LOG%"

python -X utf8 georisk_dados.py --exportar --sem-arquivo >> "%LOG%" 2>&1

if errorlevel 1 (
    echo FALHA na coleta>> "%LOG%"
    exit /b 1
)

REM Chuva estimada em grade, para as 520 estacoes sem pluviometro. Incremental
REM (so as horas que faltam) e tolerante a falha: se o INPE estiver fora, a
REM coleta principal ja foi gravada acima e nao pode ser derrubada por isto.
python -X utf8 georisk_grade.py --coletar --horas 48 --limite 48 >> "%LOG%" 2>&1
if errorlevel 1 echo AVISO: grade MERGE indisponivel nesta rodada>> "%LOG%"

REM ---------------------------------------------------------------------------
REM PROJETAR, mas so quando a projecao estiver velha.
REM
REM Esta tarefa coletava e NAO projetava. O painel le `projecao_cache` do banco
REM local, entao a projecao daqui envelhecia ate alguem rodar a mao -- foi
REM encontrada com 64 h de atraso, e o painel exibindo a tarja de defasagem.
REM Quem projetava era so o workflow do GitHub, e o resultado dele vai para o
REM CSV versionado, nao para este banco.
REM
REM O portao e a IDADE do proprio resultado, nao o relogio: mesma licao do
REM workflow, onde a janela de 15 min a cada 3 h nunca era acertada.
REM
REM A decisao mora no PYTHON, via --se-velha, e nao aqui. A primeira versao
REM punha a regra neste arquivo, com python embutido e `if errorlevel`, e o
REM bloco simplesmente NAO EXECUTOU: sem erro, sem linha de log, nada. Entre
REM `%%` escapado, parenteses dentro de bloco e redirecionamento, o .cmd e
REM fragil demais para carregar regra. Aqui fica so a chamada.
REM
REM Com MultipleInstances=IgnoreNew e teto de 25 min, a rodada longa apenas
REM faz o gatilho seguinte ser ignorado: uma vez por hora a coleta pula um
REM ciclo de 15 min. E o preco de ter projecao fresca, e e barato.
REM
REM -u obrigatorio: sem ele, se o passo for morto por tempo a saida fica no
REM buffer e o log sai VAZIO, sem uma linha de diagnostico.
REM ---------------------------------------------------------------------------
python -u -X utf8 georisk_hidrologia.py --projetar --se-velha 1 --exportar dados\projecao_local.csv >> "%LOG%" 2>&1
if errorlevel 1 echo AVISO: projecao falhou nesta rodada>> "%LOG%"

echo OK>> "%LOG%"
exit /b 0
