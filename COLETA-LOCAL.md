# Coleta e sincronização local

A conferência manual no GitHub Pages processa os CSVs no navegador. O download autenticado roda no Windows, em um perfil separado do Edge. O coletor envia ao Firebase somente horário, status e contagens agregadas.

## Executar no Windows

1. Baixe o projeto e instale Python e Edge. No terminal da pasta, execute `py -m pip install --user playwright keyring`.
2. Execute `py coletor.py`. O painel local abre no navegador.
3. Em **Importação automática**, cole o link da página **Estagiários** do Airtable. Informe o número do contrato e os filtros em **Configuração dos relatórios**.
4. Clique em **Importar dos sistemas** para salvar o link e iniciar a coleta. Se houver uma validação, clique em **Abrir login oficial**, conclua a autenticação no Edge, feche essa janela e repita a importação.
5. Depois do primeiro teste, salve o horário. O coletor precisa ficar aberto e o Windows ligado e conectado. Se o coletor abrir depois do horário, ele ainda tenta rodar uma vez naquele dia. A hora é a hora local do Windows.

Ao concluir a conferência, clique em **Baixar relatório Excel** no resultado. O arquivo tem abas de resumo, registros em comum, divergências por sistema e duplicados. O navegador salva o Excel no computador.

Se aparecer a orientação de exportação manual, volte ao Airtable aberto pelo coletor. Confira os filtros **Status** e **Cliente**. Clique nos três pontos e em **Export data as CSV**. Se o Edge perguntar o que fazer com o arquivo, clique em **Salvar**. O painel retoma a conferência ao receber o CSV.

O coletor confere os filtros **Status** e **Cliente** da tela **Estagiários** antes de exportar. Quando a seleção existente é diferente ou não pode ser confirmada, o painel pede o ajuste na janela do Airtable. A conferência reaplica os filtros configurados sobre o CSV recebido. Os arquivos temporários são descartados depois da coleta. Os detalhes do cruzamento ficam disponíveis apenas durante a execução do programa local.

## Autorizar o coletor no Firebase

O projeto `conferencia-de-estagiarios` já está criado. O arquivo `firebase-web.json` contém a configuração pública do aplicativo. A conta Google de quem consulta ou coleta precisa ter um perfil ativo no Firestore.

Se a equipe estiver usando o projeto já criado, siga os passos 4 e 5 abaixo.

### Provisionar outro projeto

1. Crie o projeto, registre um aplicativo Web, habilite **Authentication → Google** e crie o Firestore em modo de produção. Autorize `localhost` no Authentication para o coletor, além do domínio da publicação que usará o histórico.
2. Copie apenas o objeto de configuração Web para `%LOCALAPPDATA%\CIEE-Conferencia\firebase-web.local.json`. Mantenha o `authDomain` padrão do projeto. A configuração Web também pode ser servida como `firebase-web.json` junto à página do histórico. Ela contém identificadores do aplicativo, nunca chaves administrativas.
3. Confirme o ID do projeto novo antes de implantar. Na pasta do projeto, execute `firebase deploy --only firestore:rules --project ID-DO-NOVO-PROJETO` com a CLI autenticada para esse projeto.
4. Depois que um usuário entrar com Google pela primeira vez, copie o UID exibido em **Authentication → Users**. No Firestore Console, crie o documento `usuarios_login/<UID>` com `ativo` do tipo booleano igual a `true` e `perfil` do tipo string igual a `leitor`, `coletor` ou `admin`. Para revogar acesso, altere `ativo` para `false` no Firebase.
5. No painel local, entre com a conta Google de perfil `coletor` ou `admin` e clique em **Autorizar a sincronização neste Windows**. A autorização fica no cofre de credenciais do Windows. Para invalidar uma sessão, revogue o acesso do perfil ou as sessões do usuário no Firebase.

A fila local guarda apenas resumos e eventos pendentes. A sincronização reenvia documentos com o mesmo identificador em caso de falha temporária. A conta Firebase do coletor é avaliada pelas regras do Firestore em cada envio.
