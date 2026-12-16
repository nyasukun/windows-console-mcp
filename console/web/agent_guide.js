let initialization;

function macConnection(url, fingerprint, foreground = false) {
  const endpoint = new URL(url);
  if (endpoint.protocol !== 'https:' || !/^\d{1,3}(\.\d{1,3}){3}$/.test(endpoint.hostname) ||
      !/^[a-f0-9]{64}$/.test(fingerprint)) throw Error('Invalid certificate metadata');
  // Only a numeric address and the public leaf fingerprint enter the shell.
  const address = endpoint.hostname + ':' + (endpoint.port || '443');
  const launch = foreground ? `code=$(curl -sS --noproxy '*' --max-time 10 --cacert "$tmp" -X POST -o /dev/null -w '%{http_code}' https://${address}/mcp)
if [ "$code" != 401 ]; then echo "想定外の HTTP $code です。接続先を確認してください。"; exit 1; fi
echo "ターミナルから TLS 接続成功。トークンなしのため HTTP 401 です。"
"$cli" service stop
export NODE_EXTRA_CA_CERTS="$tmp" NO_PROXY="$direct" no_proxy="$direct"
echo "このウィンドウを開いたまま、数秒待って OpenCode アプリを開いてください。"
"$cli" serve --service --hostname 127.0.0.1` : `mv "$tmp" "$cert"
"$cli" service set env NO_PROXY "$direct"
"$cli" service set env NODE_EXTRA_CA_CERTS "$cert"
"$cli" service start`;
  return `(
set -e
umask 077
cli="/Applications/OpenCode.app/Contents/Resources/opencode-cli"
if [ ! -x "$cli" ]; then cli=$(command -v opencode); fi
dir="$HOME/.config/opencode"
mkdir -p "$dir"
cert="$dir/windows-console-mcp.pem"
old=$("$cli" service get env NODE_EXTRA_CA_CERTS)
if [ -z "$old" ]; then old="$NODE_EXTRA_CA_CERTS"; fi
if [ -n "$old" ] && [ "$old" != "$cert" ]; then
  echo "設定済みの証明書ファイルを保持します。公開証明書を既存の CA バンドルに追加してください。"
  exit 1
fi
tmp=$(mktemp "$dir/windows-console.XXXXXXXX")
trap 'rm -f "$tmp"' EXIT
openssl s_client -connect ${address} </dev/null 2>/dev/null | openssl x509 -out "$tmp"
digest=$(openssl x509 -in "$tmp" -outform DER | shasum -a 256 | cut -d ' ' -f 1)
if [ "$digest" != "${fingerprint}" ]; then echo "証明書の指紋が一致しません"; exit 1; fi
direct=$("$cli" service get env NO_PROXY)
if [ -z "$direct" ]; then direct="$NO_PROXY"; fi
if [ -z "$direct" ]; then direct="$no_proxy"; fi
case ",$direct," in
  *,${endpoint.hostname},*) ;;
  ,,) direct="${endpoint.hostname}" ;;
  *) direct="$direct,${endpoint.hostname}" ;;
esac
${launch}
)`;
}

async function loadGuide() {
  const response = await fetch('/ui/agent_guide.html');
  if (!response.ok) throw Error('MCP接続ガイドを読み込めません');
  const markup = new DOMParser().parseFromString(await response.text(), 'text/html');
  const guide = markup.querySelector('#agent-guide');
  if (!guide) throw Error('MCP接続ガイドを読み込めません');
  document.body.append(guide);
  return bindGuide(guide);
}

export async function openAgentGuide(target = {}) {
  initialization ??= loadGuide().catch(error => {
    initialization = undefined;
    throw error;
  });
  const open = await initialization;
  open(target);
}

function bindGuide(guide) {
  const feedback = document.querySelector('#copy-feedback');
  const sseStatus = document.querySelector('#sse-status');
  const sseDetails = document.querySelector('#sse-details');
  const reveal = document.querySelector('#sse-reveal');
  const tokenPanel = document.querySelector('#sse-token-panel');
  const token = document.querySelector('#sse-token');
  const mac = guide.querySelector('#sse-mac');
  const macStatus = guide.querySelector('#sse-mac-status');
  let sseRequest;

  async function loadMacCommand(url, signal) {
    try {
      const response = await fetch('/api/mcp/sse/certificate', {method: 'HEAD', signal, cache: 'no-store'});
      if (!response.ok) throw Error('Certificate not available');
      if (signal.aborted) return;
      const fingerprint = response.headers.get('X-Certificate-SHA256');
      guide.querySelector('#sse-mac-command').textContent = macConnection(url, fingerprint);
      guide.querySelector('#sse-mac-foreground').textContent = macConnection(url, fingerprint, true);
      mac.hidden = false;
    } catch {
      if (!signal.aborted) macStatus.textContent = '証明書を確認できないため、Mac 用のコマンドを生成できません。';
    }
  }

  async function readSSE(revealToken = false) {
    const signal = sseRequest.signal;
    try {
      const response = await fetch('/api/mcp/sse' + (revealToken ? '/token' : ''),
        {method: revealToken ? 'POST' : 'GET', signal, cache: 'no-store'});
      const result = await response.json();
      if (!response.ok) throw Error(result.error || 'SSEサーバーの情報を確認できません。');
      if (signal.aborted) return;
      if (revealToken) {
        token.textContent = result.token;
        tokenPanel.hidden = false;
        reveal.textContent = 'トークンを隠す';
      } else {
        document.querySelector('#sse-url').textContent = result.url;
        document.querySelector('#sse-opencode').textContent = JSON.stringify({mcp: {servers: {
          'windows-console': {type: 'remote', url: new URL('/mcp', result.url).href, protocol: 'legacy', oauth: false,
            headers: {Authorization: 'Bearer {env:WINDOWS_CONSOLE_MCP_TOKEN}'}}
        }}}, null, 2);
        sseDetails.hidden = false;
        loadMacCommand(result.url, signal);
      }
      sseStatus.textContent = '';
    } catch (error) {
      if (!signal.aborted) sseStatus.textContent = error.message;
    } finally {
      if (!signal.aborted) reveal.disabled = false;
    }
  }

  function hideToken() {
    token.textContent = '';
    tokenPanel.hidden = true;
    reveal.textContent = 'トークンを表示';
  }

  reveal.onclick = () => {
    if (!tokenPanel.hidden) {
      hideToken();
      return;
    }
    reveal.disabled = true;
    readSSE(true);
  };
  guide.addEventListener('close', () => {
    sseRequest?.abort();
    hideToken();
  });

  function open(vm) {
    const name = typeof vm.name === 'string' ? vm.name.trim() : '';
    const setup = document.querySelector('#prompt-setup');
    const copySetup = document.querySelector('#copy-setup');
    const target = document.querySelector('#agent-target');
    document.querySelector('#agent-operate').hidden = !vm.id || !!vm.kind;
    document.querySelector('#iso-acquisition').hidden = Boolean(vm.id || vm.kind);
    if (vm.kind && !vm.id) {
      target.textContent = name || 'コンテナ作成前';
      setup.textContent = 'Windows Console MCP でコンテナの作成を案内してください。vm_inventory で既存端末とトポロジーを確認し、' +
        '私の確認後に次の設定で container_create を呼び出してください。\n' +
        JSON.stringify({name, kind: vm.kind, ...vm.network}, null, 2) +
        '\n返された endpoint_id を container_start に指定し、起動に失敗したら container_logs で確認してください。';
      copySetup.textContent = 'コンテナ作成の指示をコピー';
    } else if (vm.kind) {
      target.textContent = [name, vm.id].filter(Boolean).join(' · ');
      const operation = vm.kind === 'browser'
        ? 'browser_tabs でタブ一覧を調べ、私が指定したタブの画面は browser_screen で確認してください。音声とカメラの接続先は container_media で確認し、マイク・カメラのURLには対象タブの tab_id を指定してください。'
        : vm.kind === 'android'
          ? 'android_screen で画面を確認し、必要に応じて android_input と android_swipe で操作してください。APKを渡した場合は android_apk_begin、file_write_chunk、android_install_apk を使ってください。音声とカメラの接続先は container_media で確認してください。'
          : 'linux_exec で uname -a を実行し、SSH接続とLinuxの状態を確認してください。';
      const demo = vm.kind === 'linux' ? '' : '\nデモでは console_demo_show と console_demo_clear に同じ endpoint_id' +
        (vm.kind === 'browser' ? ' と対象タブの tab_id' : '') + ' を指定してください。';
      setup.textContent = 'Windows Console MCP で対象のコンテナを操作してください。endpoint_id は ' + vm.id + ' です。\n' +
        'vm_inventory で状態を調べ、停止中なら container_start で起動してください。接続できなければ container_logs を確認してください。' + operation + demo;
      copySetup.textContent = '起動・接続確認の指示をコピー';
    } else if (vm.id) {
      const prompt = 'Windows Console MCP のツールで操作してください。対象の vm_id は ' + vm.id + ' です。\n';
      target.textContent = [name, vm.id].filter(Boolean).join(' · ');
      setup.textContent = prompt +
        'vm_status で状態を調べ、停止中なら vm_start で起動してください。接続できなければ vm_logs を確認してください。console_screen で現在の画面を確認し、表示内容と次の候補を日本語で報告してください。ディスク選択・アカウント情報の入力・強制停止が必要になった場合は私の確認を待ってください。';
      document.querySelector('#prompt-operate').textContent = prompt +
        'console_screen で画面を確認し、現在表示されているウィンドウと操作候補を日本語で教えてください。操作は私が指示したものだけを、同じ vm_id を指定して実行してください。';
      copySetup.textContent = '起動・セットアップ確認の指示をコピー';
    } else {
      target.textContent = name ? 'VM作成前 · ' + name : 'VM作成前';
      const selection = vm.templateId
        ? 'フォームで選んだ template_id は ' + vm.templateId + '、ネットワーク設定は ' + JSON.stringify(vm.network) + ' です。'
        : '使えるテンプレートと ISO を示し、使うテンプレートまたは ISO とネットワークを私に確認してください。テンプレートがなければ、確認した ISO とサイズで vm_template_save を使って作成してください。';
      const officialISO = document.querySelector('#windows-iso-source').href;
      const evaluationISO = document.querySelector('#windows-eval-source').href;
      setup.textContent = 'Windows Console MCP で、ISOの入手から新規Windows VMのセットアップまで案内してください。まず vm_inventory で登録済みのISO、テンプレート、既存VMを確認してください。\n' +
        '適切なISOがなければ、使うエディションと言語を私に確認し、Microsoft公式ページで x64 の ISO を選ぶ手順を案内してください。\n' +
        'Windows 11 x64 ISO: ' + officialISO + '\nEnterprise 評価版: ' + evaluationISO + '\n' +
        '手元に保存したISOはVM管理の「ISO を登録」でアップロードするよう案内してください。私がVMホスト上の絶対パスを指定した場合は vm_iso_register で登録し、vm_inventory で登録結果を確認してください。\n' +
        (name ? '新規 VM 名は ' + JSON.stringify(name) + ' です。' : 'VM 名は私に確認してください。') + '\n' + selection + '\n' +
        '同名の VM がある場合は新規作成する前に確認してください。構成が決まったら vm_create で作成し、vm_start で起動してください。作成した vm_id を報告し、同じ ID を console_screen に指定してセットアップ画面と次の選択肢を日本語で説明してください。ディスクやアカウントの選択は私の確認を待ってください。';
      copySetup.textContent = '最初のVMを作成する指示をコピー';
    }
    feedback.textContent = '';
    guide.showModal();
    sseRequest?.abort();
    sseRequest = new AbortController();
    hideToken();
    sseDetails.hidden = true;
    mac.hidden = true;
    macStatus.textContent = '';
    sseStatus.textContent = '接続先を確認しています。';
    readSSE();
  }

  guide.querySelector('form').addEventListener('submit', () => { feedback.textContent = ''; });
  for (const button of guide.querySelectorAll('[data-copy]')) {
    button.addEventListener('click', async () => {
      const source = document.getElementById(button.dataset.copy);
      try {
        await navigator.clipboard.writeText(source.textContent);
        feedback.textContent = 'コピーしました。';
      } catch {
        const range = document.createRange();
        range.selectNodeContents(source);
        const selection = window.getSelection();
        selection.removeAllRanges();
        selection.addRange(range);
        feedback.textContent = '文字列を選択しました。Ctrl+C または Command+C でコピーできます。';
      }
    });
  }
  return open;
}
