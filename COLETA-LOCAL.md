# Coleta local no Windows

A conferência com CSVs funciona abrindo o `index.html`. Para buscar os relatórios pelo Edge, baixe também o `coletor.py` e mantenha os dois arquivos na mesma pasta. A coleta depende de um teste com acesso autenticado ao Backoffice e ao Airtable.

1. Com Python e Microsoft Edge instalados, abra o terminal nessa pasta e execute `py -m pip install --user playwright`.
2. Execute `py coletor.py`. O painel abre em `http://127.0.0.1:8765`.
3. Clique em **Importar dos sistemas**. Se o painel pedir login, clique em **Abrir login oficial**, valide na janela do Edge e feche essa janela. Depois, clique novamente em **Importar dos sistemas**.
4. Depois de testar a importação, escolha um horário e clique em **Salvar agendamento**. Mantenha o coletor aberto e o Windows ligado e conectado à internet durante a execução. Se o horário passar com o coletor desligado, ele tenta executar uma vez quando for aberto no mesmo dia.

O primeiro login é feito no perfil separado do Edge que o coletor abre. Os downloads ficam temporariamente no computador, e o painel usa a última coleta disponível enquanto o programa estiver aberto.

O coletor do Airtable exporta a seleção atual da tela **Estagiários**. Os filtros no painel são aplicados sobre o CSV exportado. Para comparar outro cliente, ajuste também a seleção na tela do Airtable antes de importar.
