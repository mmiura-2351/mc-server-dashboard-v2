import type { TranslationKey } from "./index.ts";

// Japanese dictionary. Mirrors the key order of en.ts, whose comments explain
// the keys. Typed as `Record<TranslationKey, string>` so a missing or extra key
// fails typecheck (WEBUI_SPEC.md Section 7.5). Register: sentences in the
// polite desu/masu form, labels as concise noun phrases; technical terms (RCON,
// JAR, Worker, EULA, ZIP, UUID, MiB) kept as-is.
export const ja: Record<TranslationKey, string> = {
  "app.title": "MC Dashboard",

  "shell.account": "アカウント",
  "shell.switchCommunity": "コミュニティを切り替え",
  "shell.noCommunity": "コミュニティなし",
  "shell.noCommunities": "まだどのコミュニティにも所属していません。",
  "shell.communitiesError": "コミュニティを読み込めませんでした。",
  "shell.communitiesRetry": "再試行",
  "shell.language": "言語",
  "shell.language.en": "English",
  "shell.language.ja": "日本語",
  "shell.storageWarn":
    "ストレージの空きが少なくなっています（空きが {percent}% を下回っています）。",
  "shell.storageLow":
    "ストレージの空きがほとんどありません（空きが {percent}% を下回っています）。スケジュールによるバックアップはスキップされます。",
  "shell.storageBannerLink": "プラットフォーム概要を開く",

  "nav.community": "コミュニティ",
  "nav.dashboard": "ダッシュボード",
  "nav.createServer": "サーバーを作成",
  "nav.settings": "コミュニティ設定",
  "nav.admin": "プラットフォーム管理",
  "nav.adminOverview": "概要",
  "nav.adminUsers": "ユーザー",
  "nav.adminCommunities": "コミュニティ",
  "nav.adminWorkers": "Worker",
  "nav.adminVersions": "バージョンとJAR",
  "nav.adminAudit": "全体監査ログ",
  "nav.sharedResources": "共有リソース",

  "page.dashboard": "サーバー",
  "page.serverCreate": "サーバーを作成",
  "page.account": "アカウント",
  "page.adminOverview": "プラットフォーム概要",
  "page.adminUsers": "ユーザー管理",
  "page.adminCommunities": "コミュニティ",
  "page.adminWorkers": "Worker",
  "page.adminVersions": "バージョンとJAR",
  "page.adminAudit": "全体監査ログ",
  "page.placeholder":
    "プレースホルダーページ — 内容は後のフェーズで追加されます。",
  "page.notFound": "ページが見つかりません",

  "notFound.body": "お探しのページは存在しないか、移動されました。",
  "notFound.home": "ホームに戻る",

  "noCommunity.title": "コミュニティがありません",
  "noCommunity.body":
    "このアカウントはまだどのコミュニティにも所属していません。コミュニティ単位でサーバー・メンバー・設定が管理されます。",
  "noCommunity.memberHint":
    "コミュニティに追加してもらうには、プラットフォーム管理者に依頼してください。",
  "noCommunity.adminHint":
    "プラットフォーム管理者は、最初のコミュニティを作成できます。",
  "noCommunity.adminCta": "コミュニティを作成",

  "community.notFound.title": "コミュニティが見つかりません",
  "community.notFound.body":
    "このコミュニティは存在しないか、あなたはメンバーではありません。",

  "auth.toRegister": "アカウントがない場合は登録",
  "auth.toLogin": "アカウントがある場合はサインイン",

  "auth.loading": "読み込み中…",
  "auth.fieldUsername": "ユーザー名",
  "auth.fieldEmail": "メールアドレス",
  "auth.fieldPassword": "パスワード",
  "login.usernamePlaceholder": "ユーザー名",
  "login.submit": "サインイン",
  "login.submitting": "サインインしています…",
  "login.invalidCredentials": "ユーザー名またはパスワードが正しくありません。",
  "login.genericError": "サインインできませんでした。もう一度お試しください。",
  "login.sessionExpired":
    "セッションの有効期限が切れました。もう一度サインインしてください。",
  "register.usernamePlaceholder": "ユーザー名",
  "register.emailPlaceholder": "you@example.com",
  "register.confirmPassword": "パスワードの確認",
  "register.passwordHint":
    "16文字あれば長さは十分です。ユーザー名やメールアドレスを含めることはできません。よくあるパスワードは拒否されます。",
  "register.submit": "アカウントを作成",
  "register.submitting": "アカウントを作成しています…",
  "register.success": "アカウントを作成しました。サインインしてください。",
  "register.genericError":
    "アカウントを作成できませんでした。もう一度お試しください。",
  "register.registrationDisabled": "新規登録は受け付けていません。",
  "register.registrationThrottled":
    "登録の試行回数が多すぎます。時間をおいてから再度お試しください。",
  "register.errPasswordMismatch": "パスワードが一致しません。",
  "register.reason.too_short": "パスワードが短すぎます。",
  "register.reason.too_long_for_bcrypt": "パスワードが長すぎます。",
  "register.reason.insufficient_complexity":
    "パスワードが単純すぎます。より長く、または多様な文字を使ってください。",
  "register.reason.common_password":
    "よく使われるパスワードです。別のものにしてください。",
  "register.reason.contains_user_info":
    "パスワードにユーザー名やメールアドレスを含めることはできません。",
  "register.reason.simple_pattern":
    "パスワードが単純すぎるか、よくあるパターンです。",
  "register.reason.username_taken": "そのユーザー名はすでに使用されています。",
  "register.reason.email_taken": "そのメールアドレスはすでに登録されています。",
  "register.reason.invalid_username": "そのユーザー名は使用できません。",
  "register.reason.invalid_email": "有効なメールアドレスを入力してください。",

  "common.cancel": "キャンセル",
  "common.close": "閉じる",
  "common.details": "詳細",
  "common.toastRepeated": "{count} 回発生",
  "common.toastMore": "他 {count} 件",
  "common.toastDropped": "古いエラー {count} 件は表示されていません",
  "common.toastAboutServer": "{server}: {message}",
  "common.showPassword": "パスワードを表示",
  "common.hidePassword": "パスワードを非表示",
  "common.resizeColumn": "ドラッグで幅を変更、ダブルクリックでリセット",
  "common.chooseFile": "ファイルを選択",
  "common.noFileChosen": "ファイルが選択されていません",
  "common.fieldError.required": "値を入力してください。",
  "common.fieldError.tooShort": "未入力か、短すぎます。",
  "common.fieldError.tooLong": "長すぎます。",
  "common.fieldError.tooSmall": "値が小さすぎます。",
  "common.fieldError.tooLarge": "値が大きすぎます。",
  "common.fieldError.badFormat": "形式が正しくありません。",
  "common.fieldError.invalid": "値が正しくありません。",
  "common.nameTooLong": "名前は{max}文字までです。",
  "common.uploadRefusedByProxy":
    "アップロードが大きすぎるため、ダッシュボードに届く前に拒否されました。トンネルなど、ダッシュボードの手前にあるプロキシがアップロードのサイズを制限しています。",
  "common.databaseUnavailable":
    "現在、ダッシュボードのデータベースを利用できません。しばらくしてから再度お試しください。",
  "common.lifecycleLockLost":
    "操作が完了する前に中断されました。もう一度お試しください。",
  "common.serverAssigned":
    "サーバーはまだWorkerに割り当てられています。切り離されるまで待ってから、もう一度お試しください。",
  "common.deletionIncomplete":
    "このサーバーは削除が完了していないため、変更も起動もできません。もう一度削除してください。",
  "common.insufficientStorage":
    "プラットフォームの一時ディスク領域が不足しているため、何も保存されませんでした。プラットフォーム管理者に空き容量の確保を依頼してください。",
  "common.serverHeld.busy":
    "サーバーホストがこのサーバーの別の処理で使用中のため最終スナップショットを取れず、サーバーは切り離されないままです。最終スナップショットは自動で再試行されます。成功するまで待ってから、もう一度お試しください。",
  "common.serverHeld.unavailable":
    "サーバーホストが停止と最終スナップショットを完了できなかったため、サーバーは切り離されないままです。自動で再試行されます。成功するまで待ってから、もう一度お試しください。",

  "upload.label": "アップロード中",
  "upload.bytes": "{loaded} / {total}",
  "upload.percent": "{percent}%",
  "upload.elapsed": "{seconds}秒経過",

  "account.subtitle": "プロフィール・セキュリティ・所属コミュニティの管理。",
  "account.signOut": "サインアウト",
  "account.loading": "読み込み中…",
  "account.loadError":
    "アカウントを読み込めませんでした。更新してみてください。",

  "account.profile.heading": "プロフィール",
  "account.profile.username": "ユーザー名",
  "account.profile.email": "メールアドレス",
  "account.profile.save": "プロフィールを保存",
  "account.profile.saved": "プロフィールを更新しました。",

  "account.password.heading": "パスワード",
  "account.password.current": "現在のパスワード",
  "account.password.new": "新しいパスワード",
  "account.password.confirm": "新しいパスワードの確認",
  "account.password.change": "パスワードを変更",
  "account.password.changed": "パスワードを変更しました。",
  "account.password.mismatch": "新しいパスワードが一致しません。",
  "account.password.hint":
    "16文字あれば長さは十分です。ユーザー名、メールアドレス、単純なパターンは避けてください。",

  "account.memberships.heading": "メンバーシップ",
  "account.memberships.community": "コミュニティ",
  "account.memberships.none": "まだどのコミュニティにも所属していません。",
  "account.memberships.loadError":
    "メンバーシップを読み込めませんでした。更新してみてください。",

  "account.delete.heading": "危険な操作",
  "account.delete.label": "アカウントを削除",
  "account.delete.desc":
    "アカウントとすべてのメンバーシップを削除します。所有しているコミュニティは先に譲渡または削除する必要があります。",
  "account.delete.open": "削除…",
  "account.delete.dialogTitle": "アカウントを削除",
  "account.delete.dialogBody":
    "アカウントを完全に削除します。この操作は元に戻せません。確認のためユーザー名とパスワードを入力してください。",
  "account.delete.confirm": "アカウントを削除",
  "account.delete.prompt": "削除を有効にするにはユーザー名を入力",
  "account.delete.password": "確認のためパスワードを入力",

  "account.error.username_taken": "そのユーザー名はすでに使用されています。",
  "account.error.email_taken": "そのメールアドレスはすでに使用されています。",
  "account.error.invalid_username": "そのユーザー名は無効です。",
  "account.error.invalid_email": "そのメールアドレスは無効です。",
  "account.error.invalid_credentials": "現在のパスワードが正しくありません。",
  "account.error.too_short": "パスワードが短すぎます。",
  "account.error.too_long": "パスワードが長すぎます。",
  "account.error.too_long_for_bcrypt": "パスワードが長すぎます。",
  "account.error.insufficient_complexity":
    "パスワードが単純すぎます — 文字種を混ぜるか、より長くしてください。",
  "account.error.common_password":
    "そのパスワードはよく使われています。別のものにしてください。",
  "account.error.contains_user_info":
    "パスワードにユーザー名やメールアドレスを含めることはできません。",
  "account.error.simple_pattern":
    "同じ文字の繰り返しや連続した並びは避けてください。",
  "account.error.owns_community":
    "アカウントを削除する前に、所有しているコミュニティを譲渡または削除してください。",
  "account.error.last_platform_admin":
    "あなたは最後のプラットフォーム管理者のため、アカウントを削除できません。",
  "account.error.generic": "問題が発生しました。もう一度お試しください。",

  "dashboard.subtitle": "このコミュニティのサーバー。",
  "dashboard.loading": "サーバーを読み込んでいます…",
  "dashboard.loadError":
    "サーバーを読み込めませんでした。更新してみてください。",
  "dashboard.noRead": "このコミュニティのサーバーを表示する権限がありません。",
  "dashboard.empty": "まだサーバーがありません。",
  "dashboard.emptyHint": "最初のサーバーを作成して始めましょう。",
  "dashboard.emptyHintNoCreate":
    "サーバーを作成できるメンバーが追加すると、ここに表示されます。",
  "dashboard.createServer": "サーバーを作成",
  "dashboard.noWorker": "ホスト未割り当て",
  "dashboard.start": "起動",
  "dashboard.startCrashed": "再起動",
  "dashboard.stop": "停止",
  "dashboard.restart": "再起動",

  "dashboard.startServer": "{name} を起動",
  "dashboard.startCrashedServer": "{name} を再起動",
  "dashboard.stopServer": "{name} を停止",
  "dashboard.restartServer": "{name} を再起動",
  "dashboard.moreActions": "{name} のその他の操作",

  "dashboard.view.label": "サーバー一覧の表示",
  "dashboard.view.cards": "カード",
  "dashboard.view.table": "テーブル",
  "dashboard.col.name": "名前",
  "dashboard.col.state": "状態",
  "dashboard.col.type": "種類 / バージョン",
  "dashboard.col.port": "ポート",
  "dashboard.col.address": "アドレス",
  "dashboard.col.worker": "ホスト",
  "dashboard.col.actions": "操作",
  "dashboard.state.starting": "起動中",
  "dashboard.state.running": "稼働中",
  "dashboard.state.stopping": "停止中",
  "dashboard.state.stopped": "停止済み",
  "dashboard.state.restarting": "再起動中",
  "dashboard.state.crashed": "クラッシュ",
  "dashboard.state.unknown": "不明",
  "dashboard.actionFailed":
    "操作を完了できませんでした。もう一度お試しください。",
  "dashboard.lifecycle.noAnswer":
    "応答がなかったため、操作はまだ実行中の可能性があります。起動、停止、再起動には長い時間がかかることがあります。もう一度試す前に、サーバーの状態を確認してください。",
  "dashboard.stateChanged": "状態が変化しました — 更新しました。",
  "dashboard.lifecycle.portConflict":
    "起動できませんでした: ポートがすでに使用されています。",
  "dashboard.lifecycle.imageMissing":
    "起動できませんでした: サーバーのファイルが準備できていません。しばらくしてから再試行してください。",
  "dashboard.lifecycle.serverPropertiesUnreadable":
    "起動できませんでした: server.properties が通常のファイルではない（シンボリックリンクなど）か、4 MiB を超えています。サーバーを停止し、置き換え前のバックアップを復元するなどして通常のファイルに戻してから、もう一度起動してください。",
  "dashboard.lifecycle.busy":
    "このサーバーで別の操作が進行中です。しばらく待ってから再試行してください。",
  "dashboard.lifecycle.commandExpired":
    "操作は適用されませんでした: サーバーホストが他の処理で混み合っていて、時間内に実行できませんでした。もう一度お試しください。",
  "dashboard.lifecycle.commandFailed":
    "サーバーホストがこの操作を実行できませんでした。サーバーの現在の状態を確認してから再試行してください。",
  "dashboard.lifecycle.stopPending":
    "サーバーを停止できませんでした: まだ稼働中です。システムが停止を試行し続けます。",
  "dashboard.lifecycle.restartPending":
    "サーバーを再起動できませんでした: 一時的に停止している可能性があります。システムが自動的に復帰させます。",
  "dashboard.lifecycle.startPending":
    "サーバーをすぐに起動できませんでした: このサーバーで別の操作が進行中です。起動の指示は保留されたままで、システムがそのホストで自動的に起動をやり直します。取りやめる場合は、サーバーを停止してください。",
  "dashboard.lifecycle.startAlreadyRunning":
    "サーバーはすでに稼働中または起動中のため、起動する必要はありません。",
  "dashboard.lifecycle.startExpired":
    "まだ起動していません: サーバーホストが他の処理で混み合っていて、時間内に起動を実行できませんでした。起動の指示は保留されたままで、システムがそのホストで自動的に起動をやり直します。取りやめる場合は、サーバーを停止してください。",
  "dashboard.lifecycle.startUnconfirmed":
    "サーバーホストから起動の確認が取れませんでした。通常、起動の指示は保留されたままで、システムがそのホストで自動的に起動をやり直します。取りやめる場合は、サーバーを停止してください。「起動」が再び使える場合は、何も起動されていないので、もう一度起動してください。",
  "dashboard.lifecycle.startWorkerOffline":
    "サーバーホストに接続できません。「起動」が再び使える場合は、何も起動されていないので、もう一度起動してください。そうでない場合、起動の指示はホストが再接続するまで保留されます。再接続を待つか、起動を取りやめる場合はサーバーを停止してください。",
  "dashboard.lifecycle.finalSnapshotRefused":
    "サーバーホストが再び最終スナップショットを拒否したため、サーバーは切り離されないままです。最終スナップショットは自動で再試行されます。スナップショットなしで切り離すには、サーバーの画面で「保存せずに切り離す…」を使ってください。",
  "dashboard.lifecycle.creationIncomplete":
    "このサーバーは作成が完了していないため、起動できません。サーバーを削除してから、作成またはインポートをやり直してください。",
  "dashboard.lifecycle.memberNameRefused":
    "起動できませんでした: サーバーのファイルに、128 階層より深いフォルダーか 847 バイトを超えるパスがあり、サーバーホストはこのようなファイルを保存できません。サーバーを停止した状態で、「ファイル」タブからそのフォルダーを削除または移動し、もう一度起動してください。",
  "dashboard.lifecycle.launchFileIsADirectory":
    "起動できませんでした: サーバーの ops.json または whitelist.json がフォルダーになっているため、プレイヤーグループの変更を書き込めませんでした。\n「停止」が使える場合は、先に停止してください。「ファイル」タブでそのフォルダーを削除し、もう一度起動してください。フォルダーが表示されない場合は、そのまま起動してください。",
  "dashboard.lifecycle.workingSetTorn":
    "起動できませんでした: リージョンチェックで、サーバーのワールドに破損したリージョンファイルが見つかりました。プラットフォーム管理者がワールドを復旧するまで、サーバーは起動できません。",
  "dashboard.lifecycle.pinnedWorkerNotConnected":
    "起動できませんでした: このサーバーは選ばれた1台のサーバーホストでのみ動作しますが、そのホストが接続されていません。サーバーは起動していません。ホストが戻ってからもう一度起動するか、プラットフォーム管理者に選択の変更を依頼してください。",
  "dashboard.lifecycle.pinnedWorkerDraining":
    "起動できませんでした: このサーバーは選ばれた1台のサーバーホストでのみ動作しますが、そのホストはドレイン中のため、サーバーを受け付けません。サーバーは起動していません。プラットフォーム管理者に、ドレインの解除か選択の変更を依頼してください。",
  "dashboard.lifecycle.pinnedWorkerFull":
    "起動できませんでした: このサーバーは選ばれた1台のホストでのみ動作しますが、そのホストはサーバー数の上限に達しているか、このサーバーのメモリ上限に対して空きメモリが足りません。プラットフォーム管理者に選択の変更を依頼してください。",
  "dashboard.lifecycle.failedStopOrphan":
    "前回の停止が完了していないため、このサーバーのプロセスがまだ稼働している可能性があります。システムが自動的に停止処理を進めているため、しばらく待ってから再試行してください。",
  "dashboard.lifecycle.noEligibleWorker":
    "現在利用可能なサーバーホストがありません。システムが起動中の場合は、しばらく待ってから再試行してください。",
  "dashboard.lifecycle.noWorkerDraining":
    "起動できませんでした: 接続中のサーバーホストはドレイン中のため、サーバーを受け付けません。サーバーは起動していません。プラットフォーム管理者にドレインの解除を依頼してください。",
  "dashboard.lifecycle.noWorkerAtServerCap":
    "起動できませんでした: 利用可能なすべてのサーバーホストが、受け付けるサーバー数の上限に達しています。サーバーは起動していません。別のサーバーを停止するか、プラットフォーム管理者にホストの追加を依頼してください。",
  "dashboard.lifecycle.noWorkerInsufficientMemory":
    "起動できませんでした: このサーバーのメモリ上限に対して、空きメモリが足りるサーバーホストがありません。サーバーは起動していません。設定でメモリ上限を下げるか、別のサーバーを停止するか、プラットフォーム管理者にホストの追加を依頼してください。",
  "dashboard.lifecycle.workerUnavailable":
    "サーバーホストとの通信に失敗しました。しばらく待ってから再試行してください。",
  "dashboard.lifecycle.jarUnavailable":
    "サーバーファイルを準備できませんでした。しばらく待ってから再試行してください。",
  "dashboard.lifecycle.storageUnavailable":
    "起動できませんでした: サーバーのファイルを保管しているストレージを現在利用できないため、サーバーは起動していません。しばらくしてから再試行してください。解決しない場合は、プラットフォーム管理者にストレージの確認を依頼してください。",
  "dashboard.lifecycle.seedFailed":
    "起動できませんでした: サーバーのファイルを最新の状態に更新できなかったため、サーバーは起動していません。しばらくしてから再試行してください。解決しない場合は、プラットフォーム管理者にストレージの確認を依頼してください。",
  "dashboard.lifecycle.noBedrockPort":
    "起動できませんでした: このサーバーには Geyser が入っていますが、空いている Bedrock ポートがないため、サーバーは起動していません。不要なサーバーから Geyser を削除するか、プラットフォーム管理者に Bedrock ポートの追加を依頼してください。",
  "dashboard.lifecycle.stopUnconfirmed":
    "サーバーホストと通信できず、停止を確認できませんでした。すでに停止処理が進んでいる可能性があります。停止の指示は有効なままで、システムが試行を続けます。",
  "dashboard.lifecycle.restartUnconfirmed":
    "サーバーホストと通信できず、再起動を確認できませんでした。すでに復帰している可能性があります。停止したままの場合は、ホストとの接続が続いている限り、システムが自動的に起動します。",
  "dashboard.lifecycle.stopWorkerOffline":
    "サーバーホストに接続できません。停止の指示は有効です。猶予時間内にホストが戻れば、システムが停止の処理を再開します。ホストが戻ったあとでもう一度停止すれば、すぐに再開します。\nホストが戻らない場合は、もう一度停止すると最終スナップショットを取らずに切り離せ、そのあと起動すると別のホストへ移せます。ホストから受け取ったデータの保存中は、終わるまで待ってください。\nこれは、元のホストが確実に停止していると分かってから行ってください。そうでないと、同じワールドが2つのホストで同時に動く恐れがあります。",
  "dashboard.lifecycle.stopHeldWorkerOffline":
    "サーバーホストに接続できず、サーバーは切り離されないままです。ホストが停止または最終スナップショットを拒否しているため、もう一度停止しても切り離されません。\nホストが戻り、そこで停止が完了したとき、または戻らないまま再調整の待ち時間（既定で約11分）が過ぎたとき（スナップショットなし）に切り離されます。\n停止の権限を持つ人が、保存せずに切り離すこともできます。",
  "dashboard.lifecycle.restartWorkerOffline":
    "サーバーホストに接続できないため、システムはこのサーバーを再起動できません。ホストが戻ったら、もう一度再起動してください。\n別のホストへ移す場合は、停止を2回行ってから起動してください。元のホストが確実に停止していると分かってから行ってください。そうでないと、同じワールドが2つのホストで同時に動く恐れがあります。",
  "dashboard.lifecycle.stopWorkerNotYetReconnected":
    "システムの再起動後、サーバーホストがまだ再接続していないため、停止しても切り離していません。ホストがサーバーを動かしたまま戻れば、システムが停止の処理を再開します。\nホストが戻らない場合は、システムの起動から再調整の待ち時間（既定で約11分）が過ぎたあとにもう一度停止すると、最終スナップショットを取らずに切り離せます。\n別のホストへ移すのは、元のホストが確実に停止していると分かってからにしてください。",
  "dashboard.liveDegraded": "再接続中 — 表示の更新が遅れることがあります",
  "dashboard.copiedJoinHostname": "コピーしました！",
  "dashboard.bedrockLabel": "Bedrock",
  "dashboard.copiedBedrockAddress": "コピーしました！",
  "dashboard.bedrockAddressCopyTitle":
    "アドレスをコピー（ポート {port} は別のポート欄に入力）",
  "dashboard.filter.search": "名前で検索…",
  "dashboard.filter.state": "状態でフィルター",
  "dashboard.filter.stateLabel": "状態",
  "dashboard.filter.stateCount": "状態でフィルター（{count} 件選択中）",
  "dashboard.filter.clear": "クリア",
  "dashboard.filter.bucket.running": "稼働中",
  "dashboard.filter.bucket.stopped": "停止済み",
  "dashboard.filter.bucket.crashed": "クラッシュ",
  "dashboard.filter.bucket.other": "その他",
  "dashboard.filter.noMatch": "フィルター条件に一致するサーバーがありません。",
  "dashboard.sort.label": "並べ替え",
  "dashboard.sort.name": "名前",
  "dashboard.sort.state": "状態",
  "dashboard.sort.type": "種類",

  "serverDetail.loading": "サーバーを読み込んでいます…",
  "serverDetail.loadError":
    "このサーバーを読み込めませんでした。更新してみてください。",
  "serverDetail.noRead": "このサーバーを表示する権限がありません。",
  "serverDetail.notFound.title": "サーバーが見つかりません",
  "serverDetail.notFound.body":
    "このサーバーは存在しないか、あなたはこのコミュニティのメンバーではありません。",
  "serverDetail.breadcrumb": "サーバー",
  "serverDetail.crashDetail": "クラッシュ理由:",
  "serverDetail.crashBanner.guidance":
    "サーバーがクラッシュしました。再起動をクリックして再試行するか、コンソールで詳細を確認してください。",
  "serverDetail.crashBanner.autoRestart":
    "サーバーがクラッシュしました。システムが自動的に再起動します。代わりに停止することもできます。詳細はコンソールで確認してください。",
  "serverDetail.crashBanner.noAutoRestart":
    "サーバーがクラッシュしました。次に試しても同じ理由で失敗するため、自動では再起動されません。サーバーを停止し、原因を解消してから、もう一度起動してください。詳細はコンソールで確認してください。",
  "serverDetail.crashBanner.viewConsole": "コンソールを表示",
  "serverDetail.crashReason.forgeInstallOutOfMemory":
    "{loader} インストーラーがメモリ不足で終了しました。サーバーを停止し、設定でメモリ上限を引き上げてから、もう一度起動してください。",
  "serverDetail.crashReason.forgeInstallJavaIncompatible.lead":
    "このサーバーの Minecraft バージョンに対して選択される Java では {loader} インストーラーを実行できません（この {loader} ビルドが必要とするバージョンより古い Java です）。再起動しても解決しません。",
  "serverDetail.crashReason.forgeInstallJavaIncompatible.askAdmin":
    "プラットフォーム管理者に、この Minecraft バージョン用の Java イメージ設定の確認を依頼してください。",
  "serverDetail.crashReason.forgeInstallJavaIncompatible.recreate":
    "または、別の Minecraft / {loader} バージョンでサーバーを作り直してください。",
  "serverDetail.crashReason.javaIncompatible.lead":
    "このサーバーの Minecraft バージョンに対して選択される Java ではサーバーを実行できません（より新しい Java が必要です）。",
  "serverDetail.crashReason.javaIncompatible.askAdmin":
    "サーバーを停止し、プラットフォーム管理者にこの Minecraft バージョン用の Java イメージ設定の確認を依頼してください。",
  "serverDetail.crashReason.javaIncompatible.version":
    "サーバーが報告した場合は、必要なバージョンが上のクラッシュ理由に記載されています。",
  "serverDetail.crashReason.outOfMemory":
    "サーバーがメモリ不足になり、システムによって停止されました。再発を防ぐには、サーバーを停止し、設定でメモリ上限を引き上げてから、もう一度起動してください。",
  "serverDetail.installLog.view": "インストールログを表示",
  "serverDetail.installLog.hide": "インストールログを隠す",
  "serverDetail.installLog.label": "{loader} インストールログ",
  "serverDetail.installLog.loading": "インストールログを読み込み中…",
  "serverDetail.installLog.truncated":
    "末尾の {count} 行を表示しています。ログ全体は「ファイル」タブの logs/forge-install.log で確認できます。",
  "serverDetail.installLog.missing":
    "インストールログ（logs/forge-install.log）が見つかりません。",
  "serverDetail.installLog.unsettled":
    "インストールログはサーバーを停止すると読めるようになります。サーバーを停止してから、もう一度開いてください。",
  "serverDetail.installLog.tooLarge":
    "インストールログが大きすぎるため、ここには表示できません。「ファイル」タブから logs/forge-install.log をダウンロードしてください。",
  "serverDetail.installLog.error": "インストールログを読み込めませんでした。",
  "serverDetail.installLog.stale": "下のログは前回読み込んだ内容です。",
  "serverDetail.converging": "反映中…",
  "serverDetail.noWorker": "ホスト未割り当て",
  "serverDetail.worker": "ホスト",
  "serverDetail.noPort": "ポートなし",
  "serverDetail.tab.overview": "概要",
  "serverDetail.tab.console": "コンソール",
  "serverDetail.tab.files": "ファイル",
  "serverDetail.tab.backups": "バックアップ",
  "serverDetail.tab.schedules": "スケジュール",
  "serverDetail.tab.players": "プレイヤー",
  "serverDetail.tab.settings": "設定",
  "serverDetail.metric.cpu": "CPU",
  "serverDetail.metric.memory": "メモリ",
  "serverDetail.metric.players": "プレイヤー",
  "serverDetail.metric.cores": "コア",
  "serverDetail.metric.mib": "MiB",
  "serverDetail.metric.collecting": "収集中…",
  "serverDetail.metric.idle": "停止中はメトリクスがありません",
  "serverDetail.online.heading": "オンラインのプレイヤー",
  "serverDetail.online.none": "オンラインのプレイヤーはいません",
  "serverDetail.online.more": "他 {count} 人",
  "serverDetail.online.namesUnknown":
    "{count} 人がオンラインです。サーバーはプレイヤー名を報告していません。",
  "serverDetail.logTailHeading": "最近のログ",
  "serverDetail.openConsole": "コンソールを開く",
  "serverDetail.logTailEmpty": "まだログ出力がありません。",
  "serverDetail.missedEvents": "— 欠落したイベント —",
  "serverDetail.console.follow": "自動スクロール",
  "serverDetail.console.filter": "絞り込み…",
  "serverDetail.console.clear": "クリア",
  "serverDetail.console.send": "送信",
  "serverDetail.console.commandPlaceholder": "コマンドを入力…",
  "serverDetail.console.notRunning":
    "コマンドはサーバーの稼働中のみ使用できます。",
  "serverDetail.console.tooLong":
    "コマンドは{max}バイトまでです（現在{size}バイト）。短くしてから送信してください。",
  "serverDetail.commandFailed": "コマンドが失敗しました。",
  "serverDetail.console.error.workerUnavailable":
    "サーバーホストと通信できなかったため、コマンドが実行されたかどうかは不明です。再送信する前にコンソールの出力を確認してください。",
  "serverDetail.console.error.notRunning":
    "サーバーが稼働していないため、コマンドは送信されませんでした。先にサーバーを起動してください。",
  "serverDetail.console.error.failedStopOrphan":
    "サーバーの前回の停止が完了しておらず、プロセスがまだ動作している可能性があるため、コマンドは送信されませんでした。システムが自動的に停止処理を進めています。",
  "serverDetail.console.error.commandDropped":
    "サーバーが応答せずにコンソール接続（RCON）を切断したため、コマンドが実行されたか不明です。再試行の前に、コンソールの出力とサーバーの状態を確認してください。実行されていなければ短くしてください。長いコマンドを破棄するネットワークがあります。",
  "serverDetail.console.error.serverPropertiesUnreadable":
    "コマンドは送信されませんでした: server.properties が通常のファイルではない（シンボリックリンクなど）か 4 MiB を超え、コンソール接続（RCON）を開けません。サーバーを停止し、置き換え前のバックアップを復元するなどして通常のファイルに戻してください。",
  "serverDetail.console.error.commandExpired":
    "コマンドは実行されませんでした: サーバーホストが他の処理で混み合っていて、時間内に実行できませんでした。もう一度送信してください。",
  "serverDetail.console.error.rconFailed":
    "サーバーのコンソール接続（RCON）でエラーが発生したため、コマンドが実行されていない可能性があります。再送信する前にコンソールの出力を確認してください。",
  "serverDetail.start": "起動",
  "serverDetail.startAwaitsRelease":
    "停止が完了してサーバーが切り離されるのを待っています…",
  "serverDetail.startCrashed": "再起動",
  "serverDetail.stop": "停止",
  "serverDetail.stopGraceful": "停止（通常）",
  "serverDetail.stopForce": "強制停止",
  "serverDetail.forceStop.dialogTitle": "サーバーを強制停止しますか？",
  "serverDetail.forceStop.dialogBody.lead":
    "未保存のデータ（チャンク、プレイヤーの進行状況）が失われる可能性があります。",
  "serverDetail.forceStop.dialogBody.skips":
    "強制停止は、保存とコンソールの停止コマンドを省略します。",
  "serverDetail.forceStop.dialogBody.kill":
    "サーバープロセスに終了を要求し、約30秒以内に終了しなければ強制終了します。",
  "serverDetail.forceStop.confirm": "強制停止",
  "serverDetail.held.busy":
    "サーバーホストがこのサーバーの別の処理で使用中のため、最終スナップショットをまだ取れていません。最終スナップショットは自動で再試行されます。成功するまで、このサーバーの起動・編集・バックアップ・削除はできません。",
  "serverDetail.held.unavailable":
    "サーバーホストが停止と最終スナップショットを完了できませんでした。自動で再試行されます。成功するまで、このサーバーの起動・編集・バックアップ・削除はできません。",
  "serverDetail.snapshotFailed.title":
    "最終スナップショットの保存を確認できませんでした",
  "serverDetail.snapshotFailed.body.lead":
    "このサーバーが最後に停止したとき、最新のワールドの保存を確認できませんでした。理由: {reason}。",
  "serverDetail.snapshotFailed.body.files":
    "最新のファイルはホスト {worker} に残っています。",
  "serverDetail.snapshotFailed.body.otherHost":
    "サーバーが別のホストで起動すると、前回のスナップショット以降の変更は失われます。",
  "serverDetail.snapshotFailed.body.delete":
    "サーバーを削除した場合も、前回のスナップショット以降の変更は失われます。",
  "serverDetail.snapshotFailed.body.clears":
    "この表示は、サーバーが再び稼働するか、スナップショットが成功すると消えます。",
  "serverDetail.unsavedChanges.sameHost":
    "元のホストで起動しても、先にファイルを編集・復元していたときは、その変更は置き換えられます。前回の起動以降のプレイヤーグループの変更がまだファイルに書かれていないときも同じです。",
  "serverDetail.unsavedChanges.damagedFiles":
    "元のホストがファイルの破損を検出した場合は、ファイルを保持し、プラットフォーム管理者がワールドを復旧するまでサーバーを起動しません。",
  "serverDetail.snapshotFailed.reason.transferFailed":
    "ホストは、スナップショットがストレージに届いたことを確認できませんでした (transfer_failed)",
  "serverDetail.snapshotFailed.reason.notConnected":
    "ホストが接続されていなかったため、スナップショットを取得していません (not_connected)",
  "serverDetail.snapshotFailed.reason.notSent":
    "ダッシュボードの設定が足りず、ホストにスナップショットを依頼できませんでした (not_sent)",
  "serverDetail.snapshotFailed.reason.other": "ホストが {status} を返しました",
  "serverDetail.snapshotFailed.sessionEnded.title":
    "最終スナップショットの失敗が続いています",
  "serverDetail.snapshotFailed.sessionEnded.body.lead":
    "ホスト {worker} は、このサーバーの最終スナップショットの取得中に接続が切れ続けており、最新のワールドはまだ保存されていません。成功するまで、起動・編集・バックアップ・削除はできません。",
  "serverDetail.snapshotFailed.sessionEnded.body.action":
    "ホスト {worker} を確認してください。最終スナップショットはホストの接続中に自動で再試行され、もう一度停止するとすぐに再試行されます。",
  "serverDetail.snapshotFailed.sessionEnded.body.files":
    "最新のファイルはホスト {worker} に残っており、サーバーはこのホストから切り離されないままです。",
  "serverDetail.snapshotFailed.sessionEnded.body.offlineWait":
    "ホストをオフラインにした場合は、ホストが戻らないまま再調整の待ち時間（既定で約11分）が過ぎると、スナップショットなしで切り離されます。",
  "serverDetail.snapshotFailed.sessionEnded.body.offlineStop":
    "ホストがオフラインの間は、もう一度停止すると、ホストから受け取り済みのデータの保存が終わった後、再試行ではなくスナップショットなしで切り離されます。",
  "serverDetail.snapshotFailed.sessionEnded.body.clears":
    "この表示は、スナップショットが成功するか、サーバーが切り離されると消えます。",
  "serverDetail.workingSet.incomplete.title":
    "スナップショットが拒否されています: リージョンファイルが欠けています",
  "serverDetail.workingSet.incomplete.body.lead":
    "このサーバーの最新のスナップショットは保存されていません。ホスト上のワールドに、保存済みのコピーにあるリージョンファイルの一部（下に一覧があります）がありません。解消されるまでスナップショットは毎回拒否されます。",
  "serverDetail.workingSet.incomplete.body.recover":
    "復旧するには、サーバーを停止してください。ファイルが誤って失われた場合はバックアップを復元し、意図して削除した場合はファイルタブで同じファイルを削除してください。",
  "serverDetail.workingSet.incomplete.body.loss":
    "次の起動では保存済みのコピーが読み込まれるため、最後に成功したスナップショット以降の変更は失われます。",
  "serverDetail.workingSet.incomplete.body.why":
    "このまま保存するとワールドのその部分が失われます。保存済みのコピーは変わっていません。",
  "serverDetail.workingSet.incomplete.body.clears":
    "この表示は、スナップショットが成功すると消えます。",
  "serverDetail.workingSet.incomplete.truncated":
    "一覧は省略されています。実際にはこれより多くのファイルが欠けています。",
  "serverDetail.workingSet.corrupt.title":
    "最新のスナップショットが拒否されました: リージョンファイルが破損していました",
  "serverDetail.workingSet.corrupt.body.lead":
    "このサーバーの最新のスナップショットは保存されていません。リージョンチェックで、ワールドに破損したリージョンファイルが見つかったためです。破損したリージョンファイルがあるワールドのスナップショットは拒否されます。",
  "serverDetail.workingSet.corrupt.body.recover":
    "ワールドがまだ復旧されていない場合は、サーバーを停止してください。その後プラットフォーム管理者がワールドを復旧すると、サーバーを再び起動できます。",
  "serverDetail.workingSet.corrupt.body.clears":
    "この表示はスナップショットが成功すると消えるため、ワールドの復旧後も残っていることがあります。",
  "serverDetail.workingSetTorn.title":
    "起動できません: ワールドの破損が見つかりました",
  "serverDetail.workingSetTorn.body.lead":
    "リージョンチェックで、ホスト {worker} 上のこのサーバーのワールドに破損したリージョンファイルが見つかりました。プラットフォーム管理者がワールドを復旧するまで、このサーバーはどのホストでも起動できません。",
  "serverDetail.workingSetTorn.body.clears":
    "この表示は、プラットフォーム管理者が保留を解除すると消えます。",
  "serverDetail.creationIncomplete.title": "作成が完了していません",
  "serverDetail.creationIncomplete.body.lead":
    "このサーバーの作成またはインポートが失敗したか、中断されたか、まだ処理中です。完了するまで、サーバーは起動もエクスポートもできません。",
  "serverDetail.creationIncomplete.body.action":
    "しばらくしても表示が消えない場合は、サーバーを削除してから、作成またはインポートをやり直してください。",
  "serverDetail.creationIncomplete.body.files":
    "それまではファイルが揃っていない可能性があり、スケジュールによる起動は毎回失敗として記録されます。",
  "serverDetail.release.button": "保存せずに切り離す…",
  "serverDetail.release.dialogTitle":
    "最終スナップショットを取らずにこのサーバーを切り離しますか？",
  "serverDetail.release.dialogBody.lead":
    "この操作は取り消せません。ホストはこのサーバーの最新のワールドをまだ保存しておらず、前回のスナップショット以降の変更が失われる可能性があります。",
  "serverDetail.release.dialogBody.otherHost":
    "次に別のホストで起動すると、その変更は失われます。元のホストでコピーがまだ動いていると、同じワールドが2つ同時に動く恐れがあります。",
  "serverDetail.release.confirm": "保存せずに切り離す",
  "serverDetail.release.error.notHeld":
    "このサーバーはもう最終スナップショット待ちで保留されていないため、何も切り離していません。その間に最終スナップショットが成功した可能性があります。",
  "serverDetail.release.error.inFlight":
    "このサーバーの停止または最終スナップショットがまだ進行中のため、切り離していません。しばらく待ってから、もう一度お試しください。",
  "serverDetail.restart": "再起動",
  "serverDetail.export": "エクスポート",
  "serverDetail.delete": "削除",
  "serverDetail.settings.general": "全般",
  "serverDetail.settings.name": "サーバー名",
  "serverDetail.settings.nameTooLong": "サーバー名は{max}文字までです。",
  "serverDetail.settings.gamePort": "ゲームポート",
  "serverDetail.settings.config": "設定の上書き",
  "serverDetail.settings.configKey": "キー",
  "serverDetail.settings.configValue": "値",
  "serverDetail.settings.configAdd": "上書きを追加",
  "serverDetail.settings.configRemove": "削除",
  "serverDetail.settings.configHintTyped":
    "値は入力したとおりに保存されます（motd と level-name 以外は前後の空白を除きます）。",
  "serverDetail.settings.configHintWritten":
    "サーバー停止中にここを変更して保存すると、すべての値が server.properties に書き込まれ、同じキーのファイル上の値は上書きされます。",
  "serverDetail.settings.configHintManaged":
    "ポート、RCON、リソースパックのキーはプラットフォームが管理するため、ここでは設定できません。",
  "serverDetail.settings.memoryLimit": "メモリ上限（MiB）",
  "serverDetail.settings.memoryLimitPlaceholderNoLimit": "上限なし",
  "serverDetail.settings.memoryLimitHintNoLimit":
    "このサーバーに割り当てるメモリの上限（MiB）。空欄にすると上限なしになります。",
  "serverDetail.settings.memoryLimitRangeNoLimit":
    "512〜1048576 MiB の整数を入力するか、空欄にして上限なしにしてください。",
  "serverDetail.settings.memoryLimitPlaceholderMax":
    "プラットフォームの上限（{max} MiB）",
  "serverDetail.settings.memoryLimitHintMax":
    "このサーバーに割り当てるメモリの上限（MiB）。空欄にするとプラットフォームの上限（{max} MiB）を使用します。",
  "serverDetail.settings.memoryLimitRangeMax":
    "512〜{max} MiB の整数を入力するか、空欄にしてプラットフォームの上限を使用してください。",
  "serverDetail.settings.cpuAllocation": "CPU割り当て（ミリコア）",
  "serverDetail.settings.cpuAllocationDefault": "自動",
  "serverDetail.settings.cpuAllocationHint":
    "このサーバーへのCPUの割り当て（ミリコア、1000＝1コア）。上限ではなく負荷時の相対的な割り当てで、ホストに余裕があればこれを超えて使用できます。空欄にすると自動になります。",
  "serverDetail.settings.cpuAllocationRange":
    "100〜128000 ミリコアの整数を入力するか、空欄にして自動にしてください。",
  "serverDetail.settings.slug": "参加アドレス名",
  "serverDetail.settings.slugHint":
    "小文字・数字・ハイフンのみ使用できます。先頭と末尾にハイフンは使えません。変更しなければ現在の参加アドレスが維持されます。",
  "serverDetail.settings.slugInvalid":
    "有効なDNSラベルを入力してください: 小文字・数字・ハイフンのみ、先頭と末尾にハイフン不可。",
  "serverDetail.settings.slugTaken":
    "この参加アドレス名はすでに使用されています。",
  "serverDetail.settings.save": "変更を保存",
  "serverDetail.settings.saved": "設定を保存しました。",
  "serverDetail.settings.atRestHint":
    "名前、ゲームポート、設定の変更にはサーバーの停止が必要です。",
  "serverDetail.port.available": "✓ 利用可能",
  "serverDetail.port.current": "✓ 利用可能（現在）",
  "serverDetail.port.taken": "ポートはすでに使用されています。",
  "serverDetail.port.outOfRange": "ポートが許可された範囲外です。",
  "serverDetail.port.checkError": "ポートの空き状況を確認できませんでした。",
  "serverDetail.danger.heading": "危険な操作",
  "serverDetail.danger.exportTitle": "サーバーをエクスポート",
  "serverDetail.danger.exportDesc":
    "サーバーのすべてのファイルをZIPアーカイブとしてダウンロードします。サーバーのスケジュールは、閲覧できる場合にのみ含まれます。",
  "serverDetail.danger.exportButton": "ZIPをエクスポート",
  "serverDetail.danger.deleteTitle": "サーバーを削除",
  "serverDetail.danger.deleteDesc":
    "サーバーを完全に削除します。最新のバックアップとワールドの最終アーカイブはストレージに残り、プラットフォーム管理者しかアクセスできません。",
  "serverDetail.danger.deleteButton": "削除…",
  "serverDetail.danger.deleteAwaitsRelease":
    "削除する前にサーバーを停止し、サーバーが切り離されるまでお待ちください。",
  "serverDetail.danger.deleteNotAtRest": "削除にはサーバーの停止が必要です。",
  "serverDetail.delete.dialogTitle": "サーバーを削除",
  "serverDetail.delete.dialogBody":
    "サーバーを完全に削除します。この操作は元に戻せません。最新のバックアップとワールドの最終アーカイブはストレージに残り、プラットフォーム管理者しかアクセスできません。確認のためサーバー名を入力してください。",
  "serverDetail.delete.dialogUnsaved":
    "最終スナップショットの保存を確認できなかったため、削除すると前回のスナップショット以降の変更は失われます。",
  "serverDetail.delete.confirm": "サーバーを削除",
  "serverDetail.delete.prompt": "削除を有効にするにはサーバー名を入力",
  "serverDetail.exportStarted": "エクスポートのダウンロードを開始しました。",
  "serverDetail.exportStorageUnavailable":
    "エクスポートを準備できませんでした: サーバーのファイルを保管しているストレージを現在利用できません。しばらくしてから再試行してください。解決しない場合は、プラットフォーム管理者にストレージの確認を依頼してください。",
  "serverDetail.exportSeedFailed":
    "サーバーをエクスポートできませんでした: 中断していたバックアップの復元か、プラグインや Mod の変更を完了できず、何もエクスポートしていません。しばらくしてから再試行し、続く場合はプラットフォーム管理者にストレージの確認を依頼してください。",
  "serverDetail.exportNoBedrockPort":
    "サーバーをエクスポートできませんでした: 中断した復元で Geyser が戻り、空いている Bedrock ポートがないため、何もエクスポートしていません。不要なサーバーから Geyser を削除するか、プラットフォーム管理者に Bedrock ポートの追加を依頼してください。",
  "serverDetail.exportMetadataTooLarge":
    "サーバーをエクスポートできませんでした: プラグインやMod、またはスケジュールの情報が大きすぎてインポートで読み込めないため、何もエクスポートしていません。プラグイン、Mod、スケジュールのいずれかをいくつか削除してから、もう一度エクスポートしてください。",
  "serverDetail.exportTooManySchedules":
    "サーバーをエクスポートできませんでした: スケジュールの数がインポートで扱える 1,000 個を超えているため、何もエクスポートしていません。スケジュールをいくつか削除してから、もう一度エクスポートしてください。",
  "serverDetail.exportTooManyFiles":
    "サーバーをエクスポートできませんでした: ファイルとクライアント専用 Mod の合計数がインポートで扱える 9,999 個を超えているため、何もエクスポートしていません。\nファイルのコピーは、「ファイル」タブからフォルダーをダウンロードして残せます。合計 8 GiB 以下で、ファイルとフォルダーが 1,000,000 個以下なら、「バックアップ」タブのバックアップでも残せます。",
  "serverDetail.exportTooLarge":
    "サーバーをエクスポートできませんでした: ファイル、クライアント専用 Mod、export_metadata.json の合計がインポートの上限 8 GiB を超え、何もエクスポートしていません。ファイルのコピーは、「ファイル」タブからフォルダーをダウンロードして残せます。",
  "serverDetail.deleted": "サーバーを削除しました。",
  "serverDetail.deleteStorageUnavailable":
    "サーバーを削除できませんでした: ストレージからサーバーのファイルを読み取れませんでした。しばらくしてから再試行してください。解決しない場合はファイルが破損している可能性があります。「バックアップ」タブでバックアップを復元してから削除してください。",
  "serverDetail.error.notStopped":
    "この変更を行う前にサーバーを停止してください。",
  "serverDetail.error.unsettled": "この操作にはサーバーの停止が必要です。",
  "serverDetail.error.configChanged":
    "このページを読み込んだ後にサーバーの設定が変更されたため、何も保存されていません。変更後の値をフォームに読み込みます。内容を確認してから、もう一度保存してください。",
  "serverDetail.error.seedFailed":
    "設定をサーバーのファイルに書き込めませんでした。しばらくしてからもう一度保存してください。解決しない場合は、プラットフォーム管理者にストレージの確認を依頼してください。",
  "serverDetail.error.noBedrockPort":
    "何も保存されていません: 中断していたバックアップの復元で Geyser が戻りましたが、割り当てられる Bedrock ポートがありません。不要なサーバーから Geyser を削除するか、プラットフォーム管理者に Bedrock ポートの追加を依頼してください。",
  "serverDetail.error.serverBusy":
    "このサーバーでは別の操作が実行中のため、何も変更されていません。しばらくしてからもう一度お試しください。",
  "serverDetail.error.invalidServerName":
    "そのサーバー名は使用できません。空欄にせず、制御文字を含まない名前を入力してください。",
  "serverDetail.error.serverNameExists":
    "このコミュニティには同じ名前のサーバーがすでにあります。別の名前を入力してください。",
  "serverDetail.error.portTaken": "そのゲームポートはすでに使用されています。",
  "serverDetail.error.portOutOfRange":
    "そのゲームポートは許可された範囲外です。",
  "serverDetail.error.invalidSnapshotInterval":
    "snapshot_interval_seconds は、設定された下限以上、31536000（1年）以下の整数の秒数である必要があります。",
  "serverDetail.error.retiredConfigKey":
    "backup_interval_hours は廃止されました。定期バックアップは「スケジュール」で設定してください。",
  "serverDetail.error.invalidMemoryLimit":
    "メモリ上限は 512 MiB 以上で、この環境で許可された最大値以下の整数である必要があります。",
  "serverDetail.error.invalidCpuAllocation":
    "CPU割り当ては 100〜128000 ミリコアの整数である必要があります。",
  "serverDetail.error.configTooLarge":
    "設定の上書きが大きすぎます。全体で64KiB以内に収まるよう、値を短くするか削除してください。",
  "serverDetail.error.propertiesTooLarge":
    "この変更を適用すると、server.properties がすぐに、または次回の起動でポートと RCON の設定が書き込まれたときに、起動時に読める 4 MiB を超えます。変更は行われていません。「ファイル」タブで短くしてから、もう一度お試しください。",
  "common.managedOverride":
    "「{key}」はプラットフォームが管理しているため、上書きには設定できません。変更は行われていません。その上書きを削除してから、もう一度お試しください。",
  "serverDetail.error.platformManagedKey":
    "server.properties に、Java のバージョンで読み方が異なる行があり、変更後は一部の Java がプラットフォームの管理する設定（ポート、RCON、リソースパック）を誤って読みます。変更は行われていません。「ファイル」タブで修正してから、もう一度お試しください。",
  "serverDetail.error.configNullValue":
    "値が null になっている上書きがあります。実際の値を入力するか、その行を削除してください。",
  "serverDetail.error.configInvalidShape":
    "設定の上書きはJSONオブジェクトである必要があります。入れ子は上書き全体で8階層までなので、それより深い値は階層を浅くしてください。",
  "serverDetail.error.configLoneSurrogate":
    "上書きのキーまたは値に壊れた文字（途中で欠けた絵文字など）が含まれています。該当の文字を入力し直すか削除してください。",
  "serverDetail.error.generic": "問題が発生しました。もう一度お試しください。",
  "serverDetail.eulaDialog.title": "Minecraft EULAに同意しますか？",
  "serverDetail.eulaDialog.body":
    "このサーバーを起動するには、Minecraftエンドユーザーライセンス契約（EULA）に同意する必要があります。",
  "serverDetail.eulaDialog.accept": "同意して起動",
  "serverDetail.eulaDialog.link": "Minecraft EULAを確認する",

  "backups.loading": "バックアップを読み込んでいます…",
  "backups.loadError": "バックアップを読み込めませんでした。",
  "backups.stats.loadError": "バックアップの統計を読み込めませんでした。",
  "backups.noRead": "バックアップを表示する権限がありません。",
  "backups.none": "—",
  "backups.empty": "まだバックアップがありません。",
  "backups.stat.count": "バックアップ数",
  "backups.stat.totalSize": "合計サイズ",
  "backups.stat.totalSizePartial": "判明分のみ",
  "backups.stat.newest": "最新",
  "backups.stat.oldest": "最古",
  "backups.col.created": "作成日時",
  "backups.col.source": "作成方法",
  "backups.col.condition": "状態",
  "backups.col.size": "サイズ",
  "backups.col.creator": "作成者",
  "backups.unknownSize": "不明",
  "backups.unknownCreator": "—",
  "backups.source.manual": "手動",
  "backups.source.scheduled": "定期",
  "backups.source.event": "イベント",
  "backups.source.uploaded": "アップロード",
  "backups.health.quarantined": "破損",
  "backups.health.quarantinedTitle":
    "このバックアップのデータは破損していることが判明しています。復元するとワールドが壊れる可能性があります。",
  "backups.health.unreadable": "読み取り不能",
  "backups.health.unreadableTitle.lead":
    "このバックアップは復元できません。バックアップファイルをストレージから読み出せなかったか、その中にサーバーが起動に使えないファイルが含まれています。",
  "backups.health.unreadableTitle.recheck":
    "次に管理者がバックアップの整合性チェックを実行したときに再検査されます。",
  "backups.health.unknown": "未検証",
  "backups.health.unknownTitle":
    "このバックアップは検査されていないため、状態は不明です。",
  "backups.create": "+ バックアップを作成",
  "backups.upload": "アップロード",
  "backups.download": "ダウンロード",
  "backups.restore": "復元",
  "backups.delete": "削除",
  "backups.schedule.movedNote":
    "定期バックアップは「スケジュール」で設定するようになりました。",
  "backups.retention.modeLabel": "定期バックアップの保持",
  "backups.retention.mode.none": "すべて保持",
  "backups.retention.mode.keepLast": "最新のN件を保持",
  "backups.retention.mode.tiered": "日次／週次／月次で保持",
  "backups.retention.keepLastLabel": "保持する件数",
  "backups.retention.dailyLabel": "日次",
  "backups.retention.weeklyLabel": "週次",
  "backups.retention.monthlyLabel": "月次",
  "backups.retention.hint":
    "定期バックアップにのみ適用されます。手動・アップロード・イベントのバックアップが自動削除されることはありません。",
  "backups.retention.tieredHint":
    "定期バックアップがある日・週・月（UTC基準）を新しい順に設定した数まで数え、それぞれ最新の1件を保持します。それ以外の定期バックアップは削除されます。バックアップがない日・週・月は数えません。",
  "backups.retention.damagedAndUnknownHint":
    "「破損」のバックアップは、代わりになるバックアップがほかにないときだけ保持されます。サイズが「不明」のバックアップは、ほかのバックアップの枠を取らず、自動では削除されません（手動では削除できます）。",
  "backups.retention.save": "保持設定を保存",
  "backups.retention.saved": "保持ポリシーを保存しました。",
  "backups.retention.cleared": "保持ポリシーを解除しました。",
  "backups.retention.error.keepLast":
    "1以上{max}以下の整数を入力してください。",
  "backups.retention.error.tiered":
    "0以上{max}以下の整数を入力し、少なくとも1つは0より大きい値にしてください。",
  "backups.retention.error.invalid": "その保持ポリシーは無効です。",
  "backups.retention.unboundedWarning":
    "バックアップのスケジュールが有効ですが、保持ポリシーが設定されていません。定期バックアップが際限なく溜まり、ディスクを使い切るおそれがあります。",
  "backups.retention.unboundedSetBelow": "下で保持ポリシーを設定してください。",
  "backups.restoreDialog.title": "バックアップを復元",
  "backups.restoreDialog.blocked":
    "復元するとサーバーのデータが上書きされるため、サーバーを停止する必要があります。",
  "backups.restoreDialog.blockedHint":
    "サーバーを停止してから、このダイアログを再度開いて復元を確定してください。",
  "backups.restoreDialog.blockedNoStop":
    "オペレーターにサーバーの停止を依頼してから、このダイアログを再度開いて復元を確定してください。",
  "backups.restoreDialog.stop": "サーバーを停止",
  "backups.restoreDialog.stopping": "サーバーを停止しています…",
  "backups.restoreDialog.body":
    "サーバーの現在のデータをこのバックアップで上書きします。設定タブの「設定の上書き」も、バックアップの server.properties の値に合わせて変わります。この操作は元に戻せません。",
  "backups.restoreUnavailableUnreadable":
    "このバックアップは復元できません。バックアップファイルをストレージから読み出せなかったか、その中にサーバーが起動に使えないファイルが含まれています。",
  "backups.restoreDialog.prompt": "確認のため RESTORE と入力",
  "backups.restoreDialog.phrase": "RESTORE",
  "backups.restoreDialog.confirm": "バックアップを復元",
  "backups.restoreDialog.damagedWarning":
    "このバックアップのデータは破損していることが判明しています。復元するとサーバーのワールドが壊れた状態になる可能性があり、その後修復する方法はありません。",
  "backups.restoreDialog.damagedConfirm": "破損したバックアップをそれでも復元",
  "backups.restoreDialog.damagedAck":
    "このバックアップが破損しており、修復できない壊れたワールドになる可能性があることを理解しました。",
  "backups.deleteDialog.title": "バックアップを削除",
  "backups.deleteDialog.body":
    "バックアップアーカイブを完全に削除します。この操作は元に戻せません。",
  "backups.deleteDialog.prompt": "確認のため DELETE と入力",
  "backups.deleteDialog.phrase": "DELETE",
  "backups.deleteDialog.confirm": "バックアップを削除",
  "backups.created": "バックアップを作成しました。",
  "backups.uploaded": "バックアップをアップロードしました。",
  "backups.deleted": "バックアップを削除しました。",
  "backups.restored": "バックアップを復元しました。",
  "backups.error.notStopped":
    "バックアップを復元する前にサーバーを停止してください。",
  "backups.error.unreadable":
    "このバックアップのファイルをストレージから読み出せなかったため、復元できません。",
  "backups.error.unrestorable":
    "このバックアップは復元できません。含まれている server.properties では、このサーバーを起動できません。",
  "backups.error.restoreIncomplete":
    "バックアップは復元されましたが、後続の処理が完了しませんでした。もう一度復元してください。",
  "backups.error.restoreOutcomeUnknown":
    "バックアップが復元された可能性がありますが、復元は完了しませんでした。もう一度復元してください。",
  "backups.error.restoreCorrupt":
    "復元されませんでした: このバックアップのデータは破損しています。このバックアップは「破損」として記録されました。それでも復元する場合は、復元ダイアログでリスクを了承してください。",
  "backups.error.unsettled":
    "バックアップを作成するには、サーバーが完全に停止しているか、通常どおり稼働している必要があります。先にサーバーを停止するか、起動／停止が終わってから再度お試しください。",
  "backups.error.crashed":
    "サーバーがクラッシュしています。先にサーバーを停止してから、バックアップを作成してください。",
  "backups.error.invalidArchive":
    "そのファイルは有効なバックアップアーカイブではありません。",
  "backups.error.platformManagedPath":
    "そのアーカイブには server.properties ディレクトリ、または server.properties/ 配下のエントリが含まれています。server.properties はファイルとして管理されるため、該当のエントリを削除するか移動してからアップロードしてください。",
  "backups.error.reservedName":
    "そのアーカイブの最上位に、名前が .mcsd_generation で始まるエントリがあります。このような名前はプラットフォームが使用するため予約されています。該当のエントリを削除するか名前を変更してからアップロードしてください。",
  "backups.error.workerUnavailable":
    "現在、バックアップを取得できるサーバーホストがありません。",
  "backups.error.storageUnavailable":
    "現在、バックアップストレージを利用できません。しばらくしてから再度お試しください。",
  "backups.error.uploadBusy":
    "現在、確認中のアーカイブのアップロードが多すぎます。バックアップは保存されていません。しばらくしてから再度お試しください。",
  "backups.error.serverMustBeStopped": "この操作にはサーバーの停止が必要です。",
  "backups.error.serverBusy":
    "別の操作が進行中です。完了するまでお待ちください。",
  "backups.error.serverPropertiesUnreadable":
    "バックアップを取得できませんでした: server.properties が通常のファイルではない（シンボリックリンクなど）か 4 MiB を超え、稼働中のワールドの保存を一時停止できません。サーバーの停止中は取得できます。再度起動する前に、通常のファイルに戻してください。",
  "backups.error.commandExpired":
    "バックアップを取得できませんでした: サーバーホストが他の処理で混み合っていて、時間内に実行できませんでした。もう一度お試しください。",
  "backups.error.tooLarge":
    "ファイルサイズが8 GiBのアップロード上限を超えています。",
  "backups.error.workingSetTooLarge":
    "バックアップを取得できませんでした: アーカイブが 8 GiB の上限か、ファイルとフォルダー合わせて 1,000,000 個の上限を超えます。何も保存されていません。サーバーからファイルを削除または移動してから、取得してください。",
  "backups.error.memberNameRefused":
    "バックアップを取得できず、何も保存されていません: サーバーのファイルに、128 階層より深いフォルダーか 847 バイトを超えるパスがあり、サーバーホストは保存できません。\nこのフォルダーはサーバーが稼働中に作成したもので、このフォルダーがある間は、ホストによるこれらのファイルの自動保存とサーバー停止時の保存も失敗します。\n「ファイル」タブではこのフォルダーを削除できません。削除はサーバーの停止中にしかできず、停止したサーバーのファイルにこのフォルダーは含まれないためです。",
  "backups.error.generic": "問題が発生しました。もう一度お試しください。",
  "backups.error.saveNoAnswer":
    "応答がなかったため、バックアップはまだ保存中の可能性があります。大きなバックアップでは数分かかることがあります。もう一度試す前に、ページを再読み込みして一覧を確認してください。",
  "backups.error.restoreNoAnswer":
    "応答がなかったため、バックアップはまだ復元中の可能性があります。大きなバックアップでは数分かかることがあります。もう一度試す前に、サーバーのファイルを確認してください。",
  "backups.error.gone": "このバックアップはもう存在しません。",

  "schedules.noRead": "スケジュールを表示する権限がありません。",
  "schedules.loading": "スケジュールを読み込んでいます…",
  "schedules.loadError": "スケジュールを読み込めませんでした。",
  "schedules.empty": "スケジュールはまだありません。",
  "schedules.none": "—",
  "schedules.create": "+ スケジュールを作成",
  "schedules.retentionWarning.link":
    "「バックアップ」タブで保持ポリシーを設定する",
  "schedules.edit": "編集",
  "schedules.delete": "削除",
  "schedules.history": "実行履歴",
  "schedules.enabledLabel": "スケジュール「{name}」を有効化",
  "schedules.col.name": "名前",
  "schedules.col.action": "アクション",
  "schedules.col.cadence": "周期",
  "schedules.col.timezone": "タイムゾーン",
  "schedules.col.enabled": "有効",
  "schedules.col.lastRun": "前回の実行",
  "schedules.col.nextRun": "次回の実行",
  "schedules.timesIn": "時刻は {zone} で表示しています。",
  "schedules.action.command": "コマンド送信",
  "schedules.action.start": "起動",
  "schedules.action.stop": "停止",
  "schedules.action.restart": "再起動",
  "schedules.action.backup": "バックアップ",
  "schedules.cadence.cron": "Cron: {cron}",
  "schedules.cadence.dailyAt": "毎日 {time}",
  "schedules.cadence.daysAt": "{days} {time}",
  "schedules.cadence.everySeconds": "{count}秒ごと",
  "schedules.cadence.everyMinutes": "{count}分ごと",
  "schedules.cadence.everyHours": "{count}時間ごと",
  "schedules.created": "スケジュールを作成しました。",
  "schedules.createdRetentionKept":
    "スケジュールを作成しました。サーバーにはすでに保持ポリシーがあったため、ここで選んだものではなく既存のポリシーをそのまま残しました。",
  "schedules.updated": "スケジュールを更新しました。",
  "schedules.deleted": "スケジュールを削除しました。",
  "schedules.toggle.enabled": "スケジュールを有効にしました。",
  "schedules.toggle.disabled": "スケジュールを無効にしました。",
  "schedules.dialog.createTitle": "スケジュールを作成",
  "schedules.dialog.editTitle": "スケジュールを編集",
  "schedules.dialog.nameLabel": "名前",
  "schedules.dialog.actionLabel": "アクション",
  "schedules.dialog.actionLocked":
    "アクションは変更できません。変更するには削除して作り直してください。",
  "schedules.dialog.cadenceLabel": "周期",
  "schedules.dialog.cadence.interval": "X分/時間ごとに実行",
  "schedules.dialog.cadence.daily": "毎日決まった時刻に実行",
  "schedules.dialog.cadence.weekly": "特定の曜日に実行",
  "schedules.dialog.cadence.cron": "Cron式（上級者向け）",
  "schedules.dialog.cronHelp": "標準の5フィールドCron式（分 時 日 月 曜日）",
  "schedules.dialog.day.mon": "月",
  "schedules.dialog.day.tue": "火",
  "schedules.dialog.day.wed": "水",
  "schedules.dialog.day.thu": "木",
  "schedules.dialog.day.fri": "金",
  "schedules.dialog.day.sat": "土",
  "schedules.dialog.day.sun": "日",
  "schedules.dialog.hourLabel": "時",
  "schedules.dialog.minuteLabel": "分",
  "schedules.dialog.noDaysSelected": "曜日を1つ以上選択してください。",
  "schedules.dialog.nextRuns": "次回の実行予定",
  "schedules.dialog.nextRunsLoading": "計算中…",
  "schedules.dialog.nextRunsApproximate":
    "概算値です。保存後は、この間隔で並ぶ各時刻から、間隔の10%未満の一定時間だけ遅れて実行されます。そのため、初回の実行が先頭の時刻より前になることがあります。",
  "schedules.dialog.intervalLabel": "実行間隔",
  "schedules.dialog.intervalUnitLabel": "間隔の単位",
  "schedules.dialog.unit.minutes": "分",
  "schedules.dialog.unit.hours": "時間",
  "schedules.dialog.cronLabel": "Cron式",
  "schedules.dialog.cronPlaceholder": "例: 0 4 * * *",
  "schedules.dialog.timezoneLabel": "タイムゾーン",
  "schedules.dialog.commandLabel": "コマンド",
  "schedules.dialog.commandPlaceholder":
    "例: say まもなくサーバーを再起動します",
  "schedules.dialog.enabledLabel": "有効",
  "schedules.dialog.onlyWhenRunningLabel":
    "サーバーの稼働中のみバックアップする",
  "schedules.dialog.onlyWhenRunningHint":
    "予定時刻にサーバーが停止している場合、バックアップを取らずに実行を「スキップ」として記録します。",
  "schedules.dialog.retentionKeepLastHint":
    "このサーバーには保持ポリシーがないため、スケジュールの作成と同時に設定されます。最新のN件を超える定期バックアップは、既存のものも含めて削除されます。手動・アップロード・イベントのバックアップは削除されません。",
  "schedules.dialog.retentionKeepAllHint":
    "このサーバーには保持ポリシーがないため、定期バックアップは削除するか「バックアップ」タブでポリシーを設定するまで、すべて保持されます。",
  "schedules.dialog.retentionPrune":
    "既存の定期バックアップ{count}件がすぐに削除されます。",
  "schedules.dialog.retentionPruneCounting":
    "すぐに削除される可能性のある既存の定期バックアップを数えています…",
  "schedules.dialog.retentionPruneUnknown":
    "既存の定期バックアップの件数を取得できませんでした。その一部がすぐに削除される可能性があります。",
  "schedules.dialog.retentionPruneAck":
    "この件数を超える既存の定期バックアップが削除されることを理解しました。",
  "schedules.dialog.warningsLabel": "プレイヤーへの警告",
  "schedules.dialog.warningsHint":
    "アクションの指定分前にメッセージを通知します（最大5ステップ）。",
  "schedules.dialog.warning.offset": "何分前",
  "schedules.dialog.warning.message": "メッセージ",
  "schedules.dialog.warning.add": "+ 警告を追加",
  "schedules.dialog.warning.remove": "削除",
  "schedules.dialog.save": "変更を保存",
  "schedules.dialog.create": "スケジュールを作成",
  "schedules.error.invalidCron": "Cron式が正しくありません。",
  "schedules.error.invalidCadence":
    "周期は間隔かCron式のどちらか一方のみを指定してください。",
  "schedules.error.intervalTooShort": "間隔は60秒以上にしてください。",
  "schedules.error.invalidTimezone": "タイムゾーンが正しくありません。",
  "schedules.error.intervalTooLong": "間隔は{max}時間までです。",
  "schedules.error.invalidName": "名前が正しくありません。",
  "schedules.error.nameExists": "その名前のスケジュールは既に存在します。",
  "schedules.error.invalidCommand": "実行するコマンドを入力してください。",
  "schedules.error.commandTooLong":
    "コマンドが長すぎます。コンソールコマンドは{max}バイトまでです。",
  "schedules.error.warningTooLong": "警告メッセージは{max}バイトまでです。",
  "schedules.error.invalidWarnings":
    "警告は1〜120分（間隔より短い）の重複しないオフセットとメッセージが必要です。",
  "schedules.error.generic": "問題が発生しました。もう一度お試しください。",
  "schedules.error.gone": "このスケジュールはもう存在しません。",
  "schedules.error.retentionNotSet":
    "スケジュールは作成されましたが、保持ポリシーを設定できませんでした。定期バックアップは引き続き無制限に保持されます。「バックアップ」タブで設定してください。",
  "schedules.deleteDialog.title": "スケジュールを削除",
  "schedules.deleteDialog.body":
    "「{name}」を削除しますか？実行履歴も一緒に削除されます。",
  "schedules.deleteDialog.confirm": "スケジュールを削除",
  "schedules.runs.title": "実行履歴 — {name}",
  "schedules.runs.loading": "実行履歴を読み込んでいます…",
  "schedules.runs.loadError": "実行履歴を読み込めませんでした。",
  "schedules.runs.empty": "まだ実行記録はありません。",
  "schedules.runs.col.outcome": "結果",
  "schedules.runs.col.detail": "詳細",
  "schedules.runs.col.started": "開始",
  "schedules.runs.col.finished": "終了",
  "schedules.runs.outcome.success": "成功",
  "schedules.runs.outcome.failure": "失敗",
  "schedules.runs.outcome.skipped": "スキップ",
  "schedules.runs.outcome.unknown": "不明",
  "schedules.runs.unknownDetail":
    "ホストから結果を確認できませんでした。操作は実行されたか、これから反映される可能性があります。",
  "schedules.notice.failed": "スケジュールによる{action}に失敗しました",
  "schedules.notice.unknown":
    "スケジュールによる{action}の結果を確認できませんでした",
  "schedules.notice.recovered": "スケジュールによる{action}が再び成功しました",
  "schedules.notice.skipped": "スケジュールによる{action}をスキップしました",
  "schedules.notice.action.command": "コマンド送信",
  "schedules.notice.action.start": "起動",
  "schedules.notice.action.stop": "停止",
  "schedules.notice.action.restart": "再起動",
  "schedules.notice.action.backup": "バックアップ",

  "files.denied": "このサーバーのファイルを表示する権限がありません。",
  "files.runningNotice":
    "サーバーの稼働中は、ファイルの編集が即座に反映されます。アップロード、ダウンロード、検索、フォルダの作成、名前の変更、移動、削除、展開、貼り付け、ロールバックにはサーバーの停止が必要です。",
  "files.root": "/",
  "files.loading": "読み込み中…",
  "files.heldRead": "サーバーが切り離されると読み込めるようになります。",
  "files.listError":
    "このディレクトリを一覧表示できませんでした。更新してみてください。",
  "files.openError": "このファイルを開けませんでした。",
  "files.empty": "このディレクトリは空です。",
  "files.emptyMenuHint":
    "フォルダの操作: ファイルのアップロードまたはフォルダの作成",
  "files.noSelection": "表示または編集するファイルを選択してください。",
  "files.truncated":
    "一覧が省略されました — エントリが多すぎてすべては表示できません。",
  "files.kind.symlink": "シンボリックリンク",
  "files.kind.other": "特殊ファイル",
  "files.binary": "バイナリファイル — 表示するにはダウンロードしてください。",
  "files.cannotPreview": "このファイルはプレビューできません。",
  "files.fileSize": "サイズ: {size}",
  "files.closeViewer": "ビューアーを閉じる",
  "files.editorLabel": "ファイルの内容",
  "files.upload": "アップロード",
  "files.upload.preparing": "アップロードを準備中…",
  "files.upload.batch": "{count} 件のファイル",
  "files.extractZip": "ZIPを展開",
  "files.newFolder": "新しいフォルダ",
  "files.folderName": "フォルダ名",
  "files.newName": "新しい名前",
  "files.create": "作成",
  "files.rename": "名前を変更",
  "files.delete": "削除",
  "files.download": "ダウンロード",
  "files.save": "保存",
  "files.delete.dialogTitle": "ファイルを削除",
  "files.delete.dialogBody":
    "選択したファイルまたはディレクトリを完全に削除します。",
  "files.delete.confirm": "完全に削除",
  "files.search.label": "ファイルを検索",
  "files.search.placeholder": "名前で検索…",
  "files.search.byName": "名前",
  "files.search.byContent": "内容",
  "files.search.submit": "検索",
  "files.search.empty": "一致するファイルはありませんでした。",
  "files.search.emptyTruncated":
    "検索した範囲に一致するファイルはありませんでした。すべてのファイルを調べる前に検索を打ち切りました。",
  "files.search.partial":
    "検索を打ち切るまでに見つかった結果を表示しています。すべてのファイルは調べていません。",
  "files.search.truncated":
    "最初の結果を表示しています — さらに見るには検索を絞り込んでください。",
  "files.search.error": "検索に失敗しました。もう一度お試しください。",
  "files.history": "履歴",
  "files.history.title": "バージョン履歴",
  "files.history.loading": "バージョンを読み込んでいます…",
  "files.history.error": "バージョン履歴を読み込めませんでした。",
  "files.history.empty": "以前のバージョンはまだ保存されていません。",
  "files.history.hintRows":
    "各行はファイルへの1回の変更で、変更した日時と人、変更直前の内容を示します。サーバーの稼働中に保存した場合、履歴に残るのは前回のスナップショット時点の内容だけです。",
  "files.history.hintRollback":
    "ある行にロールバックすると、その変更とそれ以降の変更がすべて取り消されます。",
  "files.history.hintKept":
    "保持されるのは最新のバージョンだけです（既定で10件）。ファイルを作成した人と、保持されている最も古い内容を書いた人は表示されません。",
  "files.history.notRecorded": "記録なし",
  "files.history.rollback": "ロールバック",
  "files.history.close": "閉じる",
  "files.history.preview.title": "バージョンのプレビュー",
  "files.history.preview.close": "プレビューを閉じる",
  "files.history.preview.loading": "バージョンを読み込んでいます…",
  "files.history.preview.error": "このバージョンを読み込めませんでした。",
  "files.history.preview.binary": "このバージョンはプレビューできません。",
  "files.history.preview.tooLarge":
    "このバージョンは、プレビューできる4 MiBを超えています。",
  "files.history.showChanges": "変更を表示",
  "files.history.diff.titleToVersion": "{from} から {to} までの変更",
  "files.history.diff.titleToCurrent": "{from} から現在のファイルまでの変更",
  "files.history.diff.scope":
    "この2時点の間にファイルで変わった内容をすべて表示します。実行中のサーバーやバックアップの復元が書き込んだ内容も含みます。",
  "files.history.diff.close": "変更を閉じる",
  "files.history.diff.loading": "比較しています…",
  "files.history.diff.error": "比較するバージョンを読み込めませんでした。",
  "files.history.diff.tooLarge":
    "大きすぎるため比較できません。比較できるのは {limit} までのファイルです。",
  "files.history.diff.binary":
    "バイナリファイルです。比較できるのはテキストファイルのみです。",
  "files.history.diff.sizes": "変更前: {before}。変更後: {after}。",
  "files.history.diff.tooDifferent":
    "2つのバージョンの違いが大きすぎるため、行ごとには表示できません。",
  "files.history.diff.bytesOnly":
    "テキストは同じですが、バイトが異なります。変わったのはバイトオーダーマークか文字コードだけです。",
  "files.history.diff.identical": "違いはありません",
  "files.history.diff.noNewline": "ファイル末尾に改行がありません",
  "files.history.diff.more": "ほか {count} 行は表示していません。",
  "files.rollback.dialogTitle": "ファイルをロールバック",
  "files.rollback.dialogBody":
    "現在のファイルを選択したバージョンで置き換えます。サーバーを停止する必要があります。",
  "files.rollback.confirm": "今すぐロールバック",
  "files.saved": "ファイルを保存しました。",
  "files.uploaded": "アップロードが完了しました。",
  "files.folderCreated": "フォルダを作成しました。",
  "files.renamed": "名前を変更しました。",
  "files.deleted": "削除しました。",
  "files.rolledBack": "選択したバージョンにロールバックしました。",
  "files.error.notStopped": "この操作にはサーバーの停止が必要です。",
  "files.error.rollbackServerMustBeStopped":
    "ファイルをロールバックする前にサーバーを停止してください。",
  "files.error.contentDirProtected":
    "このディレクトリは{noun}タブで管理されています。コンテンツの追加・削除は{noun}タブをご利用ください。",
  "files.error.goToContentTab": "{noun}タブへ移動",
  "files.error.tooLarge":
    "ファイルサイズが512 MiBのアップロード上限を超えています。",
  "files.error.folderNotListed":
    "アップロードしませんでした。このフォルダの内容がまだ読み込まれていないため、既存のファイルを置き換えるおそれがあります。内容が表示されてから、もう一度お試しください。",
  "files.error.notFound": "ファイルまたはディレクトリが見つかりません。",
  "files.error.fileTooLarge":
    "ファイルサイズが上限を超えています（アップロード: 512 MiB、編集: 4 MiB）。server.properties は、編集・アップロード・名前の変更・ロールバックのどれでも、次回の起動でポートと RCON の設定が書き込まれた後も 4 MiB 以内にしてください。",
  "files.error.archiveTooLarge":
    "アーカイブが大きすぎるため展開できません。エントリ数はフォルダーを含めて 10,000 以下、展開後の合計サイズは 512 MiB 以下である必要があります。何も展開されていません。",
  "files.error.invalidPath": "ファイルパスが無効です。",
  "files.error.isDirectory":
    "ディレクトリをファイルとして開くことはできません。",
  "files.error.notDirectory":
    "指定されたパスはディレクトリではなくファイルです。",
  "files.error.symlinkRefused": "シンボリックリンクは許可されていません。",
  "files.error.nameTooLong": "名前が長すぎます。",
  "files.error.pathTooDeep":
    "パスの階層が深すぎます。サーバーファイルのフォルダーは 128 階層までです。",
  "files.error.pathTooLong":
    "パスが長すぎます。パスは 847 バイトまで、新しいフォルダーのパスは 842 バイトまでです。",
  "files.error.invalidNameCharacter":
    "名前に使用できない文字（制御文字や \\ など）が含まれています。別の名前を指定してください。",
  "files.error.nameNoLongerAllowed":
    "この名前は使用できなくなりました。編集するにはファイル名を変更してください。",
  "files.error.invalidFilename":
    "このファイル名は使用できません。制御文字や / \\ を含まず、長すぎない名前に変更して、再度アップロードしてください。",
  "files.error.platformManagedKey":
    "server.properties の「{key}」はプラットフォームが管理しているため、この操作では変更できません。",
  "files.error.platformManagedPath":
    "server.properties はプラットフォームが管理しているため、そのパスにディレクトリを置くことはできません。",
  "files.error.reservedName":
    "サーバーファイルでは、どの階層でも .dir という名前と、最上位で .mcsd_generation で始まる名前はプラットフォームが使用するため予約されています。別の名前を指定してください。",
  "files.error.invalidArchive":
    "アーカイブを読み取れませんでした。破損している、途中で切れている、またはパスワードで保護されている可能性があります。何も展開されていません。",
  "files.error.unencodableText":
    "このファイルは UTF-8 ではないか、このバージョンの Minecraft が Latin-1 でしか読まないため、Latin-1（ISO-8859-1）で保存します。入力された文字の一部は Latin-1 で表せません。該当する文字を削除してから保存し直してください。",
  "files.error.editTooLarge":
    "エディターで保存できるのは4 MiBまでです。ダウンロードして手元で編集し、アップロードしてください。",
  "files.error.invalidInput": "リクエストが無効です。",
  "files.error.workerUnavailable":
    "サーバーエージェントが切断されています。しばらくしてから再度お試しください。",
  "files.error.storageUnavailable":
    "現在、ファイルストレージを利用できません。しばらくしてから再度お試しください。",
  "files.error.storageMayHaveApplied":
    "変更の途中でファイルストレージが応答しなくなったため、変更の一部または全部が反映されている可能性があります。ファイルを確認し、必要であればもう一度お試しください。",
  "files.error.uploadBusy":
    "現在、確認中のアーカイブのアップロードが多すぎます。何も展開されていません。しばらくしてから再度お試しください。",
  "files.error.serverBusy":
    "このサーバーでは別の変更が進行中です。しばらくしてからもう一度お試しください。",
  "files.error.fileInTheWay":
    "パスの途中でフォルダーが必要な場所にファイルがあるため、操作を完了できません。",
  "files.error.nameTaken":
    "同じ名前のファイルまたはフォルダーがすでに存在します。",
  "files.error.conflict": "競合が発生したため、操作を完了できませんでした。",
  "files.error.readUnsettled":
    "サーバーがファイルを読み込める状態にありません（起動中・停止中、またはクラッシュしている場合など）。サーバーが稼働中または停止済みになると、このファイルを読み込めます。",
  "files.error.readTooLarge":
    "このファイルは、エディターで開ける4 MiBを超えています。代わりにダウンロードしてください。",
  "files.error.readTooLargeRunning":
    "このファイルは、エディターで開ける4 MiBを超えています。サーバーを停止してから、ダウンロードしてください。",
  "files.error.extractNoAnswer":
    "応答がなかったため、ファイルはまだ展開中の可能性があります。大きなアーカイブでは数分かかることがあります。もう一度試す前に、ページを再読み込みしてこのフォルダーを確認してください。",
  "files.error.generic": "問題が発生しました。もう一度お試しください。",
  "files.dropZone": "ここにファイルをドロップしてアップロード",
  "files.selectAll": "すべて選択",
  "files.deselectAll": "すべて解除",
  "files.selectedCount": "{count}件選択中",
  "files.bulk.delete": "選択項目を削除",
  "files.bulk.delete.dialogTitle": "選択項目の削除",
  "files.bulk.delete.dialogBody":
    "選択した{count}件を完全に削除します。この操作は元に戻せません。",
  "files.bulk.delete.confirm": "すべて削除",
  "files.bulk.delete.progress": "削除中 {done}/{total}…",
  "files.bulk.delete.done": "{done} 件を削除しました。",
  "files.bulk.delete.partial":
    "{done}/{total} 件を削除しました。{failed} 件失敗しました。",
  "files.bulk.download": "選択項目をダウンロード",
  "files.bulk.download.progress": "ダウンロード中 {done}/{total}…",
  "files.bulk.download.done": "{done} 件をダウンロードしました。",
  "files.bulk.download.partial":
    "{done}/{total} 件をダウンロードしました。{failed} 件失敗しました。",
  "files.bulk.download.tooLarge":
    "選択ファイルの合計サイズ ({size}) が 512 MiB のダウンロード上限を超えています。",
  "files.bulk.download.stopped":
    "選択項目の合計が 512 MiB のダウンロード上限を超えたため、ダウンロードを中止しました。何も保存されていません。",
  "files.bulk.download.folderNote":
    "フォルダのサイズは事前にわかりません。合計が 512 MiB の上限を超えた時点でダウンロードを中止します。",
  "files.error.downloadTooLarge":
    "ファイルサイズ ({size}) がブラウザでのダウンロード上限 (512 MiB) を超えています。",
  "files.bulk.move": "選択項目を移動",
  "files.bulk.move.dialogTitle": "選択項目の移動",
  "files.bulk.move.destLabel": "移動先ディレクトリ",
  "files.bulk.move.destHint":
    "サーバーの最上位フォルダーへ移動するには / と入力します。",
  "files.bulk.move.confirm": "移動",
  "files.bulk.move.progress": "移動中 {done}/{total}…",
  "files.bulk.move.done": "{done} 件を移動しました。",
  "files.bulk.move.partial":
    "{done}/{total} 件を移動しました。{failed} 件失敗しました。",
  "files.bulk.upload.progress": "アップロード中 {done}/{total}…",
  "files.bulk.upload.done": "{done} 件のファイルをアップロードしました。",

  "files.moved": "移動しました。",
  "files.error.moveConflict":
    "{name} を移動できません：移動先に同名のファイルが既に存在します。",

  "files.contextMenu.open": "開く",
  "files.contextMenu.download": "ダウンロード",
  "files.contextMenu.downloadZip": "ZIPとしてダウンロード",
  "files.contextMenu.rename": "名前を変更",
  "files.contextMenu.delete": "削除",
  "files.contextMenu.upload": "ファイルをアップロード",
  "files.contextMenu.newFolder": "新しいフォルダ",
  "files.contextMenu.extractHere": "ここに展開",
  "files.contextMenu.copy": "コピー",
  "files.contextMenu.moveTo": "移動先…",
  "files.contextMenu.paste": "貼り付け",
  "files.copied": "クリップボードにコピーしました。",
  "files.pasted": "貼り付けしました。",

  "files.nav.back": "戻る",
  "files.nav.forward": "進む",

  "files.unsaved.title": "未保存の変更",
  "files.unsaved.body": "未保存の変更があります。破棄しますか？",
  "files.unsaved.discard": "破棄",
  "files.changed.title": "ファイルが変更されました",
  "files.changed.body":
    "未保存の変更がある間に、サーバー上のファイルが変更されました。未保存の変更を破棄して、新しい内容を表示しますか？キャンセルした場合、保存すると新しい内容を上書きします。",
  "files.unreadUnderDraft.title": "ファイルを再読み込みできませんでした",
  "files.unreadUnderDraft.body":
    "このファイルを再読み込みできなかったため、サーバー上で変更されたかどうかがわかりません。未保存の変更を破棄しますか？キャンセルした場合、保存するとサーバー上のファイルを上書きします。",

  "files.overwrite.title": "ファイルが既に存在します",
  "files.overwrite.body":
    "「{name}」はこのディレクトリに既に存在します。上書きしますか？",
  "files.overwrite.overwrite": "上書き",
  "files.overwrite.skip": "スキップ",
  "files.overwrite.applyAll": "残りのすべてのファイルに適用",
  "files.overwrite.multipleFolders": "{count} 個のフォルダ",

  "players.heading": "適用中のグループ",
  "players.noRead": "グループを表示する権限がありません。",
  "players.loading": "グループを読み込んでいます…",
  "players.loadError": "グループを読み込めませんでした。更新してみてください。",
  "players.empty": "このサーバーにはまだグループが適用されていません。",
  "players.kind.op": "op",
  "players.kind.whitelist": "whitelist",
  "players.memberCount": "人",
  "players.detach": "解除",
  "players.detached": "グループを解除しました。",
  "players.attachHeading": "グループを適用",
  "players.attachEmpty": "このコミュニティのグループはすべて適用済みです。",
  "players.attachNoGroups": "このコミュニティにはまだグループがありません。",
  "players.attach": "適用",
  "players.attached": "グループを適用しました。",
  "players.manageHint": "グループの作成と編集はコミュニティ設定で行えます。",
  "players.manageLink": "コミュニティ設定",
  "players.error.unsettled":
    "サーバーが起動／停止の途中です。安定するまでお待ちください。",
  "players.error.serverMustBeStopped": "この操作にはサーバーの停止が必要です。",
  "players.error.serverBusy":
    "別の操作が進行中です。完了するまでお待ちください。",
  "players.error.workerUnavailable":
    "サーバーエージェントが切断されています。しばらくしてから再度お試しください。",
  "players.error.generic": "問題が発生しました。もう一度お試しください。",

  "sessions.heading": "セッション",
  "sessions.loading": "セッションを読み込んでいます…",
  "sessions.loadError":
    "セッションを読み込めませんでした。更新してみてください。",
  "sessions.empty": "まだセッションの記録はありません。",
  "sessions.noMore": "これ以上セッションはありません。",
  "sessions.col.source": "ソース",
  "sessions.col.hostname": "ホスト名",
  "sessions.col.playerIp": "IPアドレス（申告値）",
  "sessions.col.username": "ユーザー名（申告値）",
  "sessions.col.start": "開始",
  "sessions.col.end": "終了",
  "sessions.valueUnknown": "—",
  "sessions.active": "アクティブ",
  "sessions.source.java": "Java",
  "sessions.source.bedrock": "Bedrock",
  "sessions.source.bedrockHint":
    "フロー方式の Bedrock セッション: プレイヤーの識別情報（ユーザー名・UUID）は取得できず、IPアドレスのみが記録されます。",
  "sessions.prev": "前へ",
  "sessions.next": "次へ",

  "serverCreate.subtitle": "新しいMinecraftサーバーを作成します。",
  "serverCreate.denied": "サーバーを作成する権限がありません。",
  "serverCreate.tab.new": "新規サーバー",
  "serverCreate.tab.import": "ZIPをインポート",
  "serverCreate.tab.modpack": "モッドパック",
  "serverCreate.step.type": "種類とバージョン",
  "serverCreate.step.config": "設定とEULA",
  "serverCreate.next": "次へ",
  "serverCreate.back": "戻る",
  "serverCreate.create": "サーバーを作成",
  "serverCreate.creating": "作成しています…",
  "serverCreate.typeHeading": "サーバーの種類",
  "serverCreate.typeLoading": "サーバーの種類を読み込んでいます…",
  "serverCreate.typeLoadError":
    "バージョンカタログを読み込めませんでした。更新してみてください。",
  "serverCreate.versionLabel": "Minecraftバージョン",
  "serverCreate.versionLoading": "バージョンを読み込んでいます…",
  "serverCreate.versionLoadError":
    "この種類のバージョンを読み込めませんでした。",
  "serverCreate.type.vanilla": "Vanilla",
  "serverCreate.type.paper": "Paper",
  "serverCreate.type.fabric": "Fabric",
  "serverCreate.type.forge": "Forge",
  "serverCreate.type.neoforge": "NeoForge",
  "serverCreate.typeSub.vanilla": "公式",
  "serverCreate.typeSub.paper": "高性能フォーク",
  "serverCreate.typeSub.fabric": "軽量Mod",
  "serverCreate.typeSub.forge": "本格Mod",
  "serverCreate.typeSub.neoforge": "Forgeフォーク",
  "serverCreate.portLabel": "ゲームポート",
  "serverCreate.portHint": "空いている次のポートを自動入力しました。",
  "serverCreate.portChecking": "ポートの空き状況を確認しています…",
  "serverCreate.portAvailable": "ポートは利用可能です。",
  "serverCreate.portTaken": "ポートはすでに使用されています。",
  "serverCreate.portOutOfRange": "ポートが許可された範囲外です。",
  "serverCreate.portCheckFailed": "そのポートを確認できませんでした。",
  "serverCreate.nameLabel": "サーバー名",
  "serverCreate.namePlaceholder": "survival",
  "serverCreate.nameTooLong": "サーバー名は{max}文字までです。",
  "serverCreate.memoryLimitLabel": "メモリ上限（MiB）",
  "serverCreate.memoryLimitDefault": "既定値",
  "serverCreate.memoryLimitHint":
    "このサーバーに割り当てるメモリの上限（MiB）。空欄にすると既定値を使用します。",
  "serverCreate.memoryLimitRange":
    "512〜{max} MiB の整数を入力するか、空欄にして既定値を使用してください。",
  "serverCreate.cpuAllocationLabel": "CPU割り当て（ミリコア）",
  "serverCreate.cpuAllocationDefault": "自動",
  "serverCreate.cpuAllocationHint":
    "このサーバーへのCPUの割り当て（ミリコア、1000＝1コア）。上限ではなく負荷時の相対的な割り当てで、ホストに余裕があればこれを超えて使用できます。空欄にすると自動になります。",
  "serverCreate.cpuAllocationRange":
    "100〜128000 ミリコアの整数を入力するか、空欄にして自動にしてください。",
  "serverCreate.slugLabel": "参加アドレス名（任意）",
  "serverCreate.slugPlaceholder": "例: myserver",
  "serverCreate.slugHint":
    "小文字・数字・ハイフンのみ使用できます。空欄にするとランダムなアドレスが生成されます。",
  "serverCreate.slugInvalid":
    "有効なDNSラベルを入力してください：小文字・数字・ハイフンのみ、先頭・末尾にハイフン不可。",
  "serverCreate.propsHeading": "server.properties の上書き",
  "serverCreate.propsHint":
    "任意。初回起動時に server.properties に書き込まれるキー。",
  "serverCreate.propKeyPlaceholder": "キー（例: motd）",
  "serverCreate.propValuePlaceholder": "値",
  "serverCreate.propAdd": "上書きを追加",
  "serverCreate.propRemove": "削除",
  "serverCreate.eulaLabel": "Minecraft EULAに同意します。",
  "serverCreate.eulaWarning":
    "EULAに同意しない場合、サーバーは作成されますが、後で同意するまで起動できません。",
  "serverCreate.error.port_taken":
    "そのゲームポートはすでに使用されています。別のポートを選択してください。",
  "serverCreate.error.port_out_of_range":
    "そのゲームポートは許可された範囲外です。",
  "serverCreate.error.server_name_exists":
    "その名前のサーバーはこのコミュニティにすでに存在します。",
  "serverCreate.error.invalid_server_name": "そのサーバー名は使用できません。",
  "serverCreate.error.unknown_version":
    "そのバージョンはこの種類では利用できません。",
  "serverCreate.error.invalid_memory_limit":
    "メモリ上限は 512 MiB 以上で、この環境で許可された最大値以下の整数で指定してください。",
  "serverCreate.error.invalid_cpu_allocation":
    "CPU割り当ては 100〜128000 ミリコアの整数で指定してください。",
  "serverCreate.error.invalid_slug":
    "その参加アドレス名は無効です。小文字・数字・ハイフンのみ使用できます。",
  "serverCreate.error.slug_taken":
    "その参加アドレス名はすでに使用されています。別の名前を選択してください。",
  "serverCreate.error.config_too_large":
    "server.properties の上書きが大きすぎます。全体で64KiB以内に収まるよう、値を短くするか削除してください。",
  "serverCreate.error.config_lone_surrogate":
    "上書きのキーまたは値に壊れた文字（途中で欠けた絵文字など）が含まれています。該当の文字を入力し直すか削除してください。",
  "serverCreate.error.seed_failed":
    "サーバーは作成されましたが、作成が完了しなかったため起動できません。サーバーを削除してから、もう一度作成してください。",
  "serverCreate.error.seed_failed_deleted":
    "サーバーは作成されましたが、作成が完了する前に削除されたため、何も残っていません。もう一度作成してください。",
  "serverCreate.error.port_range_exhausted":
    "許可された範囲のゲームポートはすべて使用中です。不要なサーバーを削除するか、プラットフォーム管理者にポート範囲の拡大を依頼してください。",
  "serverCreate.error.retired_config_key":
    "backup_interval_hours は廃止されました。この上書きを削除し、サーバーの作成後に「スケジュール」で定期バックアップを設定してください。",
  "serverCreate.error.catalog_unavailable":
    "バージョンカタログに接続できないため、バージョンを確認できませんでした。しばらくしてからもう一度お試しください。",
  // 507: the API's temporary directory is full.
  "serverCreate.error.insufficient_storage":
    "プラットフォームの一時ディスク領域が不足しているため、サーバーは作成されませんでした。プラットフォーム管理者に空き容量の確保を依頼してください。",
  "serverCreate.error.invalid_snapshot_interval":
    "snapshot_interval_seconds はこのフォームでは設定できません。この上書きを削除し、サーバーの作成後に「設定」で設定してください。",
  "serverCreate.genericError":
    "サーバーを作成できませんでした。もう一度お試しください。",
  "serverCreate.import.heading": "ZIPからインポート",
  "serverCreate.import.sourceLabel": "アーカイブの種類",
  "serverCreate.import.sourceExport": "このシステムのエクスポート",
  "serverCreate.import.sourceElsewhere":
    "他の場所のサーバーフォルダーまたはワールド",
  "serverCreate.import.lead":
    "別のインスタンスからエクスポートしたZIPをアップロードします。ファイル、設定、バックアップの保持設定、EULAへの同意が引き継がれます。",
  "serverCreate.import.schedulesOff":
    "スケジュールは無効の状態で引き継がれます。必要なものをスケジュールタブで有効にしてください。",
  "serverCreate.import.settingDefault":
    "上限を超えるメモリ制限など、このインスタンスで許可されない設定は、このインスタンスの既定値になります。",
  "serverCreate.import.nameHint": "エクスポート元の名前の代わりに使われます。",
  "serverCreate.import.fileHint":
    "ファイルは合計 8 GiB まで、10,000 個未満です。",
  "serverCreate.import.leadElsewhere":
    "サーバーフォルダー（server.properties を含む）かワールド（level.dat を含む）のZIPをアップロードします。どちらもZIPの最上位か、ただ1つの最上位フォルダーの中に置いてください。",
  "serverCreate.import.worldFolder":
    "ワールドはサーバーの world/ フォルダーに置かれます。",
  "serverCreate.import.filesCarryOver":
    "フォルダーのファイルは eula.txt も含めて引き継がれます。",
  "serverCreate.import.pluginsListed":
    "mods/ と plugins/ のJARは「{tab}」タブに表示されます。",
  "serverCreate.import.pluginsListedEither":
    "mods/ と plugins/ のJARは「{mods}」タブか「{plugins}」タブに表示されます。",
  "serverCreate.import.fileHintElsewhere":
    "ファイルは合計 8 GiB まで、エントリはフォルダーを含めて 10,000 個までです。mods/ と plugins/ の各JARは 512 MiB までです。",
  "serverCreate.import.detect": "アーカイブから判別",
  "serverCreate.import.detectSub": "ファイルとワールドから",
  "serverCreate.import.detectHint":
    "種類はフォルダーのファイル（Forge、Fabric、Paper、Vanilla）、バージョンはワールドの level.dat から判別します。判別できないときや変えたいときは、ここで選んでください。",
  "serverCreate.import.fileLabel": "アーカイブ（.zip）",
  "serverCreate.import.submit": "サーバーをインポート",
  "serverCreate.import.importing": "インポートしています…",
  "serverCreate.import.noFile": "インポートするZIPファイルを選択してください。",
  "serverCreate.import.error.invalid_export_metadata":
    "そのアーカイブの export_metadata.json は、このシステムで読み取れる形式ではありません。サーバーは作成されていません。",
  "serverCreate.import.error.descriptor_present":
    "そのアーカイブはこのシステムのエクスポートで、種類とバージョンを自身で指定しています。「このシステムのエクスポート」を選択して、もう一度インポートしてください。サーバーは作成されていません。",
  "serverCreate.import.error.missing_server_type":
    "そのアーカイブからサーバーの種類を判別できなかったため、サーバーは作成されていません。「他の場所のサーバーフォルダーまたはワールド」で種類を選び、もう一度インポートしてください。ワールドには動いていたサーバーの情報がなく、フォルダーのファイルからも判別できないことがあります。",
  "serverCreate.import.error.missing_mc_version":
    "そのアーカイブのワールドの level.dat からバージョンを判別できませんでした。サーバーの種類を選び、続けてバージョンを選んでから、もう一度インポートしてください。サーバーは作成されていません。",
  "serverCreate.import.error.unknown_version":
    "そのアーカイブが指定する、またはそのワールドが持つバージョンは、その種類ではこのシステムで提供されていません（スナップショットなど）。他の場所のサーバーフォルダーまたはワールドの場合は、種類とバージョンを選んでから、もう一度インポートしてください。サーバーは作成されていません。",
  "serverCreate.import.error.unrecognized_archive_layout":
    "そのアーカイブはサーバーフォルダーでもワールドでもありません。最上位にも、ただ1つの最上位フォルダーにも、server.properties や level.dat がありません。サーバーは作成されていません。",
  "serverCreate.import.error.invalid_archive":
    "そのファイルをZIPアーカイブとして読み取れませんでした。破損している、途中で切れている、パスワードで保護されている、エントリ名に制御文字が含まれている、または同じパスがファイルとフォルダーの両方になっている可能性があります。サーバーは作成されていません。",
  "serverCreate.import.error.platform_managed_path":
    "そのアーカイブには server.properties/ 配下のファイルが含まれています。server.properties はファイルとして管理されるため、該当のエントリを削除するか移動してからインポートしてください。",
  "serverCreate.import.error.reserved_name":
    "そのアーカイブのサーバーの最上位に、名前が .mcsd_generation で始まるエントリがあります。このような名前はプラットフォームが使用するため予約されています。該当のエントリを削除するか名前を変更してからインポートしてください。",
  "serverCreate.import.error.path_too_deep":
    "そのアーカイブには、128 階層より深いフォルダーにあるエントリが含まれています。浅いフォルダーに移動してからインポートしてください。",
  "serverCreate.import.error.name_too_long":
    "そのアーカイブには、名前が 255 バイトを超えるエントリが含まれています。名前を短くしてからインポートしてください。",
  "serverCreate.import.error.path_too_long":
    "そのアーカイブには、パスが 847 バイトを超えるエントリが含まれています。パスを短くしてからインポートしてください。",
  "serverCreate.import.error.slug_taken":
    "インポート中に、割り当てようとした参加アドレス名を他のサーバーが取得しました。サーバーは作成されていません。もう一度インポートすると別の名前が割り当てられます。",
  "serverCreate.import.error.upload_busy":
    "現在、確認中のアーカイブのアップロードが多すぎます。サーバーは作成されていません。しばらくしてから再度お試しください。",
  "serverCreate.import.error.seed_failed":
    "サーバーは作成されましたが、インポートが完了しなかったため、サーバーは不完全です。サーバーを削除してから、もう一度インポートしてください。",
  "serverCreate.import.error.bedrock_port_range_exhausted":
    "サーバーは作成されましたが不完全です。Geyser 用の Bedrock ポートに空きがありません。まず Geyser が不要なサーバーから Geyser を削除するか、プラットフォーム管理者に範囲の拡大を依頼してください。次に、このサーバーを削除して再度インポートしてください。",
  "serverCreate.import.error.seed_failed_deleted":
    "サーバーは作成されましたが、インポートが完了する前に削除されたため、何も残っていません。もう一度インポートしてください。",
  "serverCreate.import.error.noAnswer":
    "応答がなかったため、インポートはまだ実行中の可能性があります。大きなアーカイブでは数分かかることがあります。もう一度試す前に、サーバー一覧を確認してください。",
  "serverCreate.import.tooLarge":
    "上限を超えているため、サーバーは作成されていません。上限: ファイル合計 8 GiB・10,000 個未満、server.properties 4 MiB（ポートと RCON の設定込み）。",
  "serverCreate.import.tooLargeElsewhere":
    "上限を超えているため、サーバーは作成されていません。上限: ファイル合計 8 GiB、フォルダー込みで 10,000 エントリ、server.properties 4 MiB（ポートと RCON の設定込み）、mods/ と plugins/ の各JAR 512 MiB。",
  "serverCreate.modpack.heading": "Modrinth のモッドパックから作成",
  "serverCreate.modpack.lead":
    "サーバーには、パックの Minecraft バージョン、ローダー（Fabric または Forge）、Mod、その他のファイルが使われます。",
  "serverCreate.modpack.clientOnly":
    "クライアント専用の Mod は記録だけで、サーバーには入りません。",
  "serverCreate.modpack.loaderBuild":
    "ローダーのビルドは、パックの指定と異なる場合があります。",
  "serverCreate.modpack.source": "取得元",
  "serverCreate.modpack.sourceSearch": "Modrinth で検索",
  "serverCreate.modpack.sourceUpload": ".mrpack ファイルをアップロード",
  "serverCreate.modpack.searchLabel": "モッドパックを検索",
  "serverCreate.modpack.searchPlaceholder": "モッドパックを検索…",
  "serverCreate.modpack.searchLoading": "検索しています…",
  "serverCreate.modpack.searchError":
    "Modrinth を検索できませんでした。しばらくしてからもう一度お試しください。",
  "serverCreate.modpack.versionsLoading": "バージョンを読み込んでいます…",
  "serverCreate.modpack.versionsError":
    "このモッドパックのバージョンを読み込めませんでした。しばらくしてからもう一度お試しください。",
  "serverCreate.modpack.versionMeta": "Minecraft {versions} 用 {loaders}",
  "serverCreate.modpack.loaderUnsupported":
    "サーバーを作成できるのは、Fabric または Forge 用のパックだけです。",
  "serverCreate.modpack.fileLabel": "モッドパックファイル（.mrpack）",
  "serverCreate.modpack.running":
    "モッドパックからの作成では、パックのファイルをすべてダウンロードするため、大きなパックでは数分かかることがあります。完了するとサーバー一覧に表示されます。",
  "serverCreate.created": "サーバー「{name}」を作成しました。",
  "serverCreate.modpack.created":
    "サーバーを作成しました。Mod {mods} 個のうち {clientOnly} 個はクライアント専用のため入っていません。パックが指定するローダーは {loader} {loaderVersion} です。",
  "serverCreate.modpack.error.noAnswer":
    "応答がなかったため、サーバーはまだ作成中の可能性があります。大きなモッドパックでは数分かかることがあり、完了するとサーバー一覧に表示されます。もう一度試す前に一覧を確認してください。",
  "serverCreate.modpack.error.uploadTooLarge":
    "アップロードが大きすぎるため、ダッシュボードに届く前に拒否されました。パックが Modrinth にある場合は、代わりに検索から選んでください。その場合はダッシュボードが自らダウンロードします。",
  "serverCreate.modpack.error.uploadFailed":
    "アップロードが完了する前に止まりました。もう一度試す前にサーバー一覧を確認してください。Modrinth にある大きなパックは、代わりに検索から選んでください。その場合はダッシュボードが自らダウンロードします。",
  "serverCreate.modpack.error.file_too_large":
    "上限を超えているため、サーバーは作成されていません。上限: .mrpack 512 MiB・10,000 エントリ・展開後 1 GiB、overrides 内の各 jar 512 MiB、server.properties 4 MiB（ポートと RCON の設定の書き込み後）。",
  "serverCreate.modpack.error.modpack_too_large":
    "そのモッドパックはインストールする内容が多すぎます。インデックスは 2 MiB 以下、ファイル数は 2,000 以下、ダウンロード量は 2 GiB 以下である必要があります。サーバーは作成されていません。",
  "serverCreate.modpack.error.invalid_archive":
    "そのファイルをモッドパックのアーカイブとして読み取れませんでした。破損している、途中で切れている、またはパスワードで保護されている可能性があります。サーバーは作成されていません。",
  "serverCreate.modpack.error.invalid_modpack_index":
    "そのファイルは有効な Modrinth モッドパックではありません。modrinth.index.json がないか、形式が正しくありません。サーバーは作成されていません。",
  "serverCreate.modpack.error.unsupported_modpack_loader":
    "このモッドパックは {loaders} 用です。サーバーを作成できるのは、ローダーが Fabric または Forge のどちらか一つであるパックだけです。サーバーは作成されていません。",
  "serverCreate.modpack.error.unsupported_modpack_loader_none":
    "このモッドパックは Mod ローダーを指定していません。サーバーを作成できるのは、Fabric または Forge 用のパックだけです。サーバーは作成されていません。",
  "serverCreate.modpack.error.modpack_host_not_allowed":
    "このモッドパックのファイルのダウンロード元が {host} になっています。ファイルは cdn.modrinth.com から HTTPS でのみダウンロードします。サーバーは作成されていません。",
  "serverCreate.modpack.error.modpack_host_not_allowed_unnamed":
    "このモッドパックに、ファイルのダウンロード元として唯一使える cdn.modrinth.com の HTTPS アドレスがないファイルがあります。サーバーは作成されていません。",
  "serverCreate.modpack.error.unknown_version":
    "このモッドパックの Minecraft バージョンは、そのローダーではバージョンカタログにありません。サーバーは作成されていません。",
  "serverCreate.modpack.error.invalid_path":
    "このモッドパックには、サーバーに置けないパスのファイルがあります（サーバーのフォルダーの外、リンク、ファイルとフォルダーを兼ねるパスなど）。サーバーは作成されていません。",
  "serverCreate.modpack.error.platform_managed_path":
    "このモッドパックは server.properties/ 配下にファイルを置こうとしていますが、server.properties はファイルとして管理されます。サーバーは作成されていません。",
  "serverCreate.modpack.error.reserved_name":
    "このモッドパックの最上位に、名前が .mcsd_generation で始まるファイルがあります。この名前はプラットフォームが使用するため予約されています。サーバーは作成されていません。",
  "serverCreate.modpack.error.path_too_deep":
    "このモッドパックには、128 階層より深いフォルダーにあるファイルがあります。サーバーは作成されていません。",
  "serverCreate.modpack.error.name_too_long":
    "このモッドパックには、名前が 255 バイトを超えるファイルがあります。サーバーは作成されていません。",
  "serverCreate.modpack.error.path_too_long":
    "このモッドパックには、パスが 847 バイトを超えるファイルがあります。サーバーは作成されていません。",
  "serverCreate.modpack.error.invalid_filename":
    "このモッドパックには、ファイル名が長すぎるなど、Mod の名前として使えない jar があります。サーバーは作成されていません。",
  "serverCreate.modpack.error.checksum_mismatch":
    "モッドパックのためにダウンロードしたファイルのチェックサムが一致しなかったため、サーバーは作成されていません。もう一度お試しください。繰り返し起きる場合は、Modrinth 上のパックのファイルが変更された可能性があります。",
  "serverCreate.modpack.error.catalog_upstream_failed":
    "Modrinth が応答しないか、Modrinth からのダウンロードが失敗したか時間切れになりました。サーバーは作成されていません。しばらくしてからもう一度お試しください。",
  "serverCreate.modpack.error.catalog_project_not_found":
    "そのモッドパックまたはバージョンは Modrinth にもうないか、そのバージョンに .mrpack ファイルがありません。サーバーは作成されていません。",
  "serverCreate.modpack.error.storage_unavailable":
    "Mod のキャッシュに書き込めなかったため、サーバーは作成されていません。しばらくしてからもう一度お試しください。",
  "serverCreate.modpack.error.plugin_cache_store_unavailable":
    "このダッシュボードのストレージには Mod のキャッシュがないため、モッドパックからサーバーを作成できません。プラットフォーム管理者に相談してください。",
  "serverCreate.modpack.error.address_taken":
    "作成中に、このサーバーに割り当てようとしたゲームポートまたは参加アドレス名を他のサーバーが取得しました。サーバーは作成されていません。もう一度試すと別のものが割り当てられます。",
  "serverCreate.modpack.error.slug_exhausted":
    "このサーバーに割り当てられる空きの参加アドレス名が見つかりませんでした。サーバーは作成されていません。もう一度お試しください。",
  "serverCreate.modpack.error.seed_failed":
    "サーバーは作成されましたが、モッドパックからの作成が完了しなかったため、サーバーは不完全です。サーバーを削除してから、もう一度作成してください。",
  "serverCreate.modpack.error.bedrock_port_range_exhausted":
    "サーバーは作成されましたが不完全です。Geyser 用の Bedrock ポートに空きがありません。まず Geyser が不要なサーバーから Geyser を削除するか、プラットフォーム管理者に範囲の拡大を依頼してください。次に、このサーバーを削除して再度作成してください。",

  "communitySettings.loading": "読み込み中…",
  "communitySettings.loadError":
    "このコミュニティを読み込めませんでした。更新してみてください。",
  "communitySettings.breadcrumb": "ダッシュボード",
  "communitySettings.tab.members": "メンバー",
  "communitySettings.tab.roles": "ロール",
  "communitySettings.tab.grants": "権限付与",
  "communitySettings.tab.groups": "グループ",
  "communitySettings.tab.audit": "監査ログ",
  "communitySettings.tab.general": "全般",

  "communitySettings.members.heading": "メンバー",
  "communitySettings.members.loading": "メンバーを読み込んでいます…",
  "communitySettings.members.loadError": "メンバーを読み込めませんでした。",
  "communitySettings.members.empty": "まだメンバーがいません。",
  "communitySettings.members.colUsername": "ユーザー名",
  "communitySettings.members.colRoles": "ロール",
  "communitySettings.members.unknownUser": "（不明なユーザー）",
  "communitySettings.members.add": "メンバーを追加…",
  "communitySettings.members.remove": "削除",
  "communitySettings.members.unassignRole": "ロールを解除",
  "communitySettings.members.assignRole": "ロールを割り当て",
  "communitySettings.members.applyRoles": "適用",
  "communitySettings.members.addDialogTitle": "メンバーを追加",
  "communitySettings.members.addDialogBody":
    "ユーザー名を正確に入力して、既存のユーザーをこのコミュニティに追加します。",
  "communitySettings.members.usernameLabel": "ユーザー名",
  "communitySettings.members.usernamePlaceholder": "ユーザー名",
  "communitySettings.members.addSubmit": "メンバーを追加",
  "communitySettings.members.addEmpty": "ユーザー名を入力してください。",
  "communitySettings.members.errUserNotFound":
    "そのユーザー名のユーザーはいません。",
  "communitySettings.members.errAlreadyMember":
    "そのユーザーはすでにこのコミュニティのメンバーです。",
  "communitySettings.members.errGeneric":
    "メンバーを追加できませんでした。もう一度お試しください。",
  "communitySettings.members.added": "メンバーを追加しました。",
  "communitySettings.members.removeDialogTitle": "メンバーを削除",
  "communitySettings.members.removeDialogBody":
    "このメンバーを削除すると、このコミュニティでのすべてのロールとサーバーごとの権限付与が取り消されます。この操作は元に戻せません。",
  "communitySettings.members.removeConfirm": "メンバーを削除",
  "communitySettings.members.removed": "メンバーを削除しました。",
  "communitySettings.members.removeError":
    "メンバーを削除できませんでした。もう一度お試しください。",
  "communitySettings.members.roleError":
    "ロールを更新できませんでした。もう一度お試しください。",
  "communitySettings.members.gone":
    "そのユーザーはもうこのコミュニティのメンバーではありません。",
  "communitySettings.members.roleChangeGone":
    "そのメンバーがもうコミュニティにいないか、ロールが存在しません。",
  "communitySettings.members.errLastOwner":
    "コミュニティにはOwnerロールを持つメンバーが少なくとも1人必要です。先に別のメンバーにOwnerロールを付与してください。",

  "communitySettings.audit.heading": "監査ログ",
  "communitySettings.audit.loading": "監査ログを読み込んでいます…",
  "communitySettings.audit.loadError": "監査ログを読み込めませんでした。",
  "communitySettings.audit.empty": "一致する監査エントリがありません。",
  "communitySettings.audit.count": "このページの監査エントリ: {count} 件",
  "communitySettings.audit.filterOperation": "操作",
  "communitySettings.audit.filterOperationPlaceholder": "例: server:start",
  "communitySettings.audit.filterActor": "実行者ID",
  "communitySettings.audit.filterActorPlaceholder": "ユーザーID",
  "communitySettings.audit.filterActorInvalid":
    "ユーザーID（UUID）である必要があります",
  "communitySettings.audit.filterSince": "開始",
  "communitySettings.audit.filterUntil": "終了",
  "communitySettings.audit.apply": "フィルターを適用",
  "communitySettings.audit.colTime": "時刻",
  "communitySettings.audit.colActor": "実行者",
  "communitySettings.audit.colOperation": "操作",
  "communitySettings.audit.colOutcome": "結果",
  "communitySettings.audit.colTarget": "対象",
  "communitySettings.audit.outcome.success": "成功",
  "communitySettings.audit.outcome.denied": "拒否",
  "communitySettings.audit.outcome.error": "エラー",
  "communitySettings.audit.systemActor": "（システム）",
  "communitySettings.audit.unknownActor": "（不明なユーザー）",
  "communitySettings.audit.details": "{time}の詳細",
  "communitySettings.audit.operationCode": "操作コード",
  "communitySettings.audit.filterByActor": "この実行者で絞り込む",
  "communitySettings.audit.filterByOperation": "この操作で絞り込む",
  "communitySettings.audit.prev": "前へ",
  "communitySettings.audit.next": "次へ",
  "communitySettings.audit.op.auth:login": "サインイン",
  "communitySettings.audit.op.auth:logout": "サインアウト",
  "communitySettings.audit.op.auth:register": "アカウント登録",
  "communitySettings.audit.op.auth:refresh": "セッション更新",
  "communitySettings.audit.op.auth:refresh_reuse": "更新トークンの再利用",
  "communitySettings.audit.op.auth:session_restore": "セッション復元",
  "communitySettings.audit.op.auth:password_change": "パスワード変更",
  "communitySettings.audit.op.auth:profile_update": "プロフィール更新",
  "communitySettings.audit.op.auth:account_delete": "アカウント削除",
  "communitySettings.audit.op.auth:session_revoke": "セッション失効",
  "communitySettings.audit.op.user:create": "ユーザー作成",
  "communitySettings.audit.op.user:deactivate": "ユーザー無効化",
  "communitySettings.audit.op.user:reactivate": "ユーザー再有効化",
  "communitySettings.audit.op.user:delete": "ユーザー削除",
  "communitySettings.audit.op.user:platform_admin_grant":
    "プラットフォーム管理者を付与",
  "communitySettings.audit.op.user:platform_admin_revoke":
    "プラットフォーム管理者を剥奪",
  "communitySettings.audit.op.community:provision": "コミュニティ作成",
  "communitySettings.audit.op.community:update": "コミュニティ更新",
  "communitySettings.audit.op.community:delete": "コミュニティ削除",
  "communitySettings.audit.op.member:add": "メンバー追加",
  "communitySettings.audit.op.member:remove": "メンバー削除",
  "communitySettings.audit.op.role:assign": "ロール割り当て",
  "communitySettings.audit.op.role:unassign": "ロール割り当て解除",
  "communitySettings.audit.op.role:create": "ロール作成",
  "communitySettings.audit.op.role:update": "ロール更新",
  "communitySettings.audit.op.role:delete": "ロール削除",
  "communitySettings.audit.op.grant:create": "権限付与",
  "communitySettings.audit.op.grant:revoke": "権限剥奪",
  "communitySettings.audit.op.server:create": "サーバー作成",
  "communitySettings.audit.op.server:update": "サーバー更新",
  "communitySettings.audit.op.server:delete": "サーバー削除",
  "communitySettings.audit.op.server:start": "サーバー起動",
  "communitySettings.audit.op.server:stop": "サーバー停止",
  "communitySettings.audit.op.server:restart": "サーバー再起動",
  "communitySettings.audit.op.server:command": "コンソールコマンド送信",
  "communitySettings.audit.op.server:release_without_snapshot":
    "最終スナップショットなしでサーバーを切り離し",
  "communitySettings.audit.op.server:adopt_instance":
    "稼働中のサーバーインスタンスを引き継ぎ",
  "communitySettings.audit.op.server:admin_stop":
    "サーバー停止（プラットフォーム管理者）",
  "communitySettings.audit.op.server:admin_delete":
    "サーバー削除（プラットフォーム管理者）",
  "communitySettings.audit.op.server:set_worker": "サーバーのWorker選択",
  "communitySettings.audit.op.server:admin_clear_torn_working_set":
    "ワールド破損による保留の解除（プラットフォーム管理者）",
  "communitySettings.audit.op.server:export": "サーバーエクスポート",
  "communitySettings.audit.op.server:import": "サーバーインポート",
  "communitySettings.audit.op.backup:create": "バックアップ作成",
  "communitySettings.audit.op.backup:restore": "バックアップ復元",
  "communitySettings.audit.op.backup:delete": "バックアップ削除",
  "communitySettings.audit.op.backup:upload": "バックアップアップロード",
  "communitySettings.audit.op.backup:download": "バックアップダウンロード",
  "communitySettings.audit.op.backup:force_restore":
    "破損したバックアップの復元",
  "communitySettings.audit.op.backup:set_retention":
    "バックアップ保持ポリシー設定",
  "communitySettings.audit.op.backup:clear_retention":
    "バックアップ保持ポリシー解除",
  "communitySettings.audit.op.backup:quarantine":
    "バックアップを破損としてマーク",
  "communitySettings.audit.op.snapshot:quarantine":
    "サーバーのスナップショットを破損としてマーク",
  "communitySettings.audit.op.backup:mark_unreadable":
    "バックアップを読み取り不能としてマーク",
  "communitySettings.audit.op.backup:delete_dangling":
    "ファイルが失われたバックアップの削除",
  "communitySettings.audit.op.file:write": "ファイル編集",
  "communitySettings.audit.op.file:rollback": "ファイルを元に戻す",
  "communitySettings.audit.op.file:upload": "ファイルアップロード",
  "communitySettings.audit.op.file:download": "ファイルダウンロード",
  "communitySettings.audit.op.file:rename": "ファイル名変更",
  "communitySettings.audit.op.file:delete": "ファイル削除",
  "communitySettings.audit.op.file:mkdir": "フォルダ作成",
  "communitySettings.audit.op.file:search": "ファイル検索",
  "communitySettings.audit.op.version:refresh": "バージョンカタログ更新",
  "communitySettings.audit.op.version:jar_gc": "ディスク容量を解放",
  "communitySettings.audit.op.worker:drain_set": "Workerをドレイン",
  "communitySettings.audit.op.worker:drain_clear": "Workerのドレイン解除",
  "communitySettings.audit.op.group:create": "プレイヤーグループ作成",
  "communitySettings.audit.op.group:update": "プレイヤーグループ更新",
  "communitySettings.audit.op.group:delete": "プレイヤーグループ削除",
  "communitySettings.audit.op.group:player_add": "グループにプレイヤー追加",
  "communitySettings.audit.op.group:player_remove":
    "グループからプレイヤー削除",
  "communitySettings.audit.op.group:attach": "プレイヤーグループを適用",
  "communitySettings.audit.op.group:detach": "プレイヤーグループを解除",
  "communitySettings.audit.op.schedule:create": "スケジュール作成",
  "communitySettings.audit.op.schedule:update": "スケジュール更新",
  "communitySettings.audit.op.schedule:delete": "スケジュール削除",
  "communitySettings.audit.op.schedule:run": "スケジュール実行",
  "communitySettings.audit.op.resource_pack:upload":
    "リソースパックアップロード",
  "communitySettings.audit.op.resource_pack:delete": "リソースパック削除",
  "communitySettings.audit.op.resource_pack:download":
    "リソースパックダウンロード",
  "communitySettings.audit.op.resource_pack:assign": "リソースパック割り当て",
  "communitySettings.audit.op.resource_pack:unassign":
    "リソースパック割り当て解除",
  "communitySettings.audit.targetType.community": "コミュニティ",
  "communitySettings.audit.targetType.user": "ユーザー",
  "communitySettings.audit.targetType.role": "ロール",
  "communitySettings.audit.targetType.grant": "権限付与",
  "communitySettings.audit.targetType.server": "サーバー",
  "communitySettings.audit.targetType.backup": "バックアップ",
  "communitySettings.audit.targetType.worker": "Worker",
  "communitySettings.audit.targetType.file": "ファイル",
  "communitySettings.audit.targetType.group": "プレイヤーグループ",
  "communitySettings.audit.targetType.resource_pack": "リソースパック",
  "communitySettings.audit.targetType.schedule": "スケジュール",

  "communitySettings.roles.heading": "ロール",
  "communitySettings.roles.loading": "ロールを読み込んでいます…",
  "communitySettings.roles.loadError": "ロールを読み込めませんでした。",
  "communitySettings.roles.empty": "まだロールがありません。",
  "communitySettings.roles.create": "新規ロール…",
  "communitySettings.roles.preset": "プリセット",
  "communitySettings.roles.edit": "編集",
  "communitySettings.roles.delete": "削除",
  "communitySettings.roles.createDialogTitle": "新規ロール",
  "communitySettings.roles.editDialogTitle": "ロールを編集",
  "communitySettings.roles.nameLabel": "ロール名",
  "communitySettings.roles.namePlaceholder": "例: モデレーター",
  "communitySettings.roles.permissionsLabel": "権限",
  "communitySettings.roles.selectAll": "すべて選択",
  "communitySettings.roles.save": "ロールを保存",
  "communitySettings.roles.created": "ロールを作成しました。",
  "communitySettings.roles.updated": "ロールを更新しました。",
  "communitySettings.roles.deleted": "ロールを削除しました。",
  "communitySettings.roles.nameEmpty": "ロール名を入力してください。",
  "communitySettings.roles.errNameTaken": "その名前はすでに使用されています。",
  "communitySettings.roles.errInvalidName": "その名前は使用できません。",
  "communitySettings.roles.errPreset": "プリセットロールは変更できません。",
  "communitySettings.roles.errChanged":
    "他のユーザーがこのロールの権限を変更しました。キャンセルしてから、もう一度ロールを編集してください。",
  "communitySettings.roles.errGeneric":
    "ロールを保存できませんでした。もう一度お試しください。",
  "communitySettings.roles.deleteError":
    "ロールを削除できませんでした。もう一度お試しください。",
  "communitySettings.roles.gone": "そのロールはもう存在しません。",
  "communitySettings.roles.deleteDialogTitle": "ロールを削除",
  "communitySettings.roles.deleteDialogBody":
    "このロールを削除すると、保持しているすべてのメンバーから削除されます。この操作は元に戻せません。",
  "communitySettings.roles.deleteConfirm": "ロールを削除",
  "communitySettings.roles.family.server": "サーバー",
  "communitySettings.roles.family.file": "ファイル",
  "communitySettings.roles.family.backup": "バックアップ",
  "communitySettings.roles.family.schedule": "スケジュール",
  "communitySettings.roles.family.member": "メンバー",
  "communitySettings.roles.family.role": "ロール",
  "communitySettings.roles.family.grant": "権限付与",
  "communitySettings.roles.family.group": "グループ",
  "communitySettings.roles.family.community": "コミュニティ",
  "communitySettings.roles.family.audit": "監査ログ",
  "communitySettings.roles.family.session": "セッション",
  "communitySettings.roles.code.server:create": "作成",
  "communitySettings.roles.code.server:read": "閲覧",
  "communitySettings.roles.code.server:update": "更新",
  "communitySettings.roles.code.server:delete": "削除",
  "communitySettings.roles.code.server:start": "起動",
  "communitySettings.roles.code.server:stop": "停止",
  "communitySettings.roles.code.server:restart": "再起動",
  "communitySettings.roles.code.server:command": "コマンド送信",
  "communitySettings.roles.code.file:read": "閲覧",
  "communitySettings.roles.code.file:edit": "編集",
  "communitySettings.roles.code.file:history": "履歴を表示",
  "communitySettings.roles.code.file:rollback": "ロールバック",
  "communitySettings.roles.code.backup:create": "作成",
  "communitySettings.roles.code.backup:read": "閲覧",
  "communitySettings.roles.code.backup:restore": "復元",
  "communitySettings.roles.code.backup:delete": "削除",
  "communitySettings.roles.code.backup:schedule": "スケジュール",
  "communitySettings.roles.code.schedule:read": "閲覧",
  "communitySettings.roles.code.schedule:manage": "管理",
  "communitySettings.roles.code.member:read": "閲覧",
  "communitySettings.roles.code.member:add": "追加",
  "communitySettings.roles.code.member:remove": "削除",
  "communitySettings.roles.code.role:read": "閲覧",
  "communitySettings.roles.code.role:manage": "管理",
  "communitySettings.roles.code.grant:read": "閲覧",
  "communitySettings.roles.code.grant:manage": "管理",
  "communitySettings.roles.code.group:read": "閲覧",
  "communitySettings.roles.code.group:manage": "管理",
  "communitySettings.roles.code.community:read": "閲覧",
  "communitySettings.roles.code.community:update": "更新",
  "communitySettings.roles.code.community:delete": "削除",
  "communitySettings.roles.code.audit:read": "閲覧",
  "communitySettings.roles.code.session:read": "閲覧",

  "communitySettings.grants.heading": "権限付与",
  "communitySettings.grants.loading": "権限付与を読み込んでいます…",
  "communitySettings.grants.loadError": "権限付与を読み込めませんでした。",
  "communitySettings.grants.empty": "まだ権限付与がありません。",
  "communitySettings.grants.create": "アクセスを付与…",
  "communitySettings.grants.colMember": "メンバー",
  "communitySettings.grants.colServer": "サーバー",
  "communitySettings.grants.colPermissions": "権限",
  "communitySettings.grants.filterLabel": "メンバーで絞り込み",
  "communitySettings.grants.filterAll": "すべてのメンバー",
  "communitySettings.grants.unknownUser": "（不明なユーザー）",
  "communitySettings.grants.revoke": "取り消し",
  "communitySettings.grants.revoked": "権限付与を取り消しました。",
  "communitySettings.grants.revokeError":
    "権限付与を取り消せませんでした。もう一度お試しください。",
  "communitySettings.grants.gone": "その権限付与はもう存在しません。",
  "communitySettings.grants.revokeDialogTitle": "権限付与を取り消し",
  "communitySettings.grants.revokeDialogBody":
    "このサーバーでのメンバーのサーバーごとの権限を削除します。この操作は元に戻せません。",
  "communitySettings.grants.revokeConfirm": "権限付与を取り消し",
  "communitySettings.grants.createDialogTitle": "サーバーごとのアクセスを付与",
  "communitySettings.grants.createDialogBody":
    "メンバーに、ロールを超えて1つのサーバーで追加の権限を付与します。",
  "communitySettings.grants.memberLabel": "メンバー",
  "communitySettings.grants.memberPlaceholder": "メンバーを選択",
  "communitySettings.grants.serverLabel": "サーバー",
  "communitySettings.grants.serverPlaceholder": "サーバーを選択",
  "communitySettings.grants.permissionsLabel": "権限",
  "communitySettings.grants.createSubmit": "権限付与を作成",
  "communitySettings.grants.created": "権限付与を作成しました。",
  "communitySettings.grants.createIncomplete":
    "メンバー、サーバー、および少なくとも1つの権限を選択してください。",
  "communitySettings.grants.createError":
    "権限付与を作成できませんでした。もう一度お試しください。",
  "communitySettings.grants.targetGone":
    "そのメンバーかサーバーはもう存在しません。",
  "communitySettings.grants.errGrantExists":
    "このメンバーにはこのサーバーの権限付与がすでにあります。別の権限を付与するには、先にそれを取り消してください。",

  "communitySettings.general.heading": "全般",
  "communitySettings.general.nameLabel": "コミュニティ名",
  "communitySettings.general.save": "名前を保存",
  "communitySettings.general.saved": "コミュニティ名を変更しました。",
  "communitySettings.general.nameTaken": "その名前はすでに使用されています。",
  "communitySettings.general.invalidName": "その名前は使用できません。",
  "communitySettings.general.saveError":
    "コミュニティ名を変更できませんでした。もう一度お試しください。",
  "communitySettings.general.dangerHeading": "危険な操作",
  "communitySettings.general.deleteTitle": "コミュニティを削除",
  "communitySettings.general.deleteDesc":
    "このコミュニティと、そのロール、メンバーシップ、プレイヤーグループを削除します。サーバーは先に削除しておく必要があります。",
  "communitySettings.general.deleteButton": "削除…",
  "communitySettings.general.deleteDialogTitle": "コミュニティを削除",
  "communitySettings.general.deleteDialogBody":
    "コミュニティと、そのロール、メンバーシップ、プレイヤーグループを完全に削除します。この操作は元に戻せません。サーバーが残っているコミュニティは削除されません。",
  "communitySettings.general.deleteConfirm": "コミュニティを削除",
  "communitySettings.general.deletePrompt":
    "削除を有効にするにはコミュニティ名を入力",
  "communitySettings.general.deleted": "コミュニティを削除しました。",
  "communitySettings.general.deleteError":
    "コミュニティを削除できませんでした。もう一度お試しください。",
  "communitySettings.general.deleteHasServers":
    "このコミュニティにはサーバーが残っています。先にこのコミュニティのサーバーを削除してください。",

  "communitySettings.groups.heading": "プレイヤーグループ",
  "communitySettings.groups.loading": "グループを読み込んでいます…",
  "communitySettings.groups.loadError": "グループを読み込めませんでした。",
  "communitySettings.groups.empty": "まだグループがありません。",
  "communitySettings.groups.create": "新規グループ…",
  "communitySettings.groups.kind.op": "op",
  "communitySettings.groups.kind.whitelist": "whitelist",
  "communitySettings.groups.memberCount": "人",
  "communitySettings.groups.expand": "管理",
  "communitySettings.groups.collapse": "閉じる",
  "communitySettings.groups.rename": "名前を変更…",
  "communitySettings.groups.delete": "削除",
  "communitySettings.groups.error":
    "問題が発生しました。もう一度お試しください。",
  "communitySettings.groups.gone": "そのグループはもう存在しません。",
  "communitySettings.groups.attachmentGone":
    "グループかサーバーがもう存在しないか、グループがそのサーバーに適用されていません。",
  "communitySettings.groups.createDialogTitle": "新規グループ",
  "communitySettings.groups.nameLabel": "グループ名",
  "communitySettings.groups.namePlaceholder": "グループ名",
  "communitySettings.groups.kindLabel": "種類",
  "communitySettings.groups.createSubmit": "グループを作成",
  "communitySettings.groups.nameEmpty": "グループ名を入力してください。",
  "communitySettings.groups.errNameTaken":
    "この名前のグループはすでに存在します。",
  "communitySettings.groups.errInvalidName": "その名前は使用できません。",
  "communitySettings.groups.created": "グループを作成しました。",
  "communitySettings.groups.renameDialogTitle": "グループ名を変更",
  "communitySettings.groups.renameSubmit": "名前を保存",
  "communitySettings.groups.renamed": "グループ名を変更しました。",
  "communitySettings.groups.deleteDialogTitle": "グループを削除",
  "communitySettings.groups.deleteDialogBody":
    "このグループを削除すると、適用されているすべてのサーバーから削除されます。この操作は元に戻せません。",
  "communitySettings.groups.deleteConfirm": "グループを削除",
  "communitySettings.groups.deleted": "グループを削除しました。",
  "communitySettings.groups.playersHeading": "プレイヤー",
  "communitySettings.groups.playersEmpty":
    "このグループにはまだプレイヤーがいません。",
  "communitySettings.groups.removePlayer": "削除",
  "communitySettings.groups.removePlayerDialogTitle": "プレイヤーを削除",
  "communitySettings.groups.removePlayerDialogBody":
    "このプレイヤーをグループから削除してもよろしいですか？",
  "communitySettings.groups.removePlayerConfirm": "プレイヤーを削除",
  "communitySettings.groups.playerRemoved": "プレイヤーを削除しました。",
  "communitySettings.groups.addPlayer": "プレイヤーを追加",
  "communitySettings.groups.uuidLabel": "UUID",
  "communitySettings.groups.uuidPlaceholder": "プレイヤーUUID",
  "communitySettings.groups.usernameLabel": "ユーザー名",
  "communitySettings.groups.usernamePlaceholder": "ユーザー名",
  "communitySettings.groups.lookUp": "UUIDを検索",
  "communitySettings.groups.playerFieldsEmpty":
    "ユーザー名とUUIDを入力するか、UUIDを検索してください。",
  "communitySettings.groups.errInvalidPlayer":
    "有効なプレイヤーUUIDではありません。",
  "communitySettings.groups.errPlayerNotFound":
    "この名前の Java 版アカウントはありません。オフラインモードと Bedrock 版のプレイヤーはUUIDを入力してください。",
  "communitySettings.groups.errLookupFailed":
    "Mojang に接続できませんでした。もう一度試すか、UUIDを入力してください。",
  "communitySettings.groups.playerAdded": "プレイヤーを追加しました。",
  "communitySettings.groups.serversHeading": "適用中のサーバー",
  "communitySettings.groups.serversLoading": "サーバーを読み込んでいます…",
  "communitySettings.groups.serversLoadError":
    "サーバーを読み込めませんでした。",
  "communitySettings.groups.serversEmpty":
    "このグループはまだどのサーバーにも適用されていません。",
  "communitySettings.groups.detach": "解除",
  "communitySettings.groups.detached": "サーバーへの適用を解除しました。",
  "communitySettings.groups.attachHeading": "サーバーに適用",
  "communitySettings.groups.attachNoRead":
    "このコミュニティのサーバーを表示する権限がありません。",
  "communitySettings.groups.attachEmpty":
    "すべてのコミュニティサーバーに適用済みです。",
  "communitySettings.groups.attach": "適用",
  "communitySettings.groups.attached": "サーバーに適用しました。",
  "communitySettings.groups.serverNameLoadError":
    "（サーバー名を読み込めませんでした）",
  "communitySettings.groups.unknownServer": "（不明なサーバー）",

  "admin.denied.title": "プラットフォーム管理者専用",
  "admin.denied.body": "プラットフォーム管理エリアへのアクセス権がありません。",
  "admin.overview.subtitle": "Workerと全体の統計 — プラットフォーム管理者専用",
  "admin.overview.loading": "プラットフォーム統計を読み込んでいます…",
  "admin.overview.loadError": "プラットフォーム統計を読み込めませんでした。",
  "admin.overview.workers": "Worker",
  "admin.overview.workersOnline": "オンライン",
  "admin.overview.workersDraining": "ドレイン中",
  "admin.overview.workersOffline": "オフライン",
  "admin.overview.servers": "稼働中サーバー",
  "admin.overview.serversHint": "Workerが稼働中と報告",
  "admin.overview.backups": "バックアップ（全体）",
  "admin.overview.jarPool": "サーバーダウンロード",
  "admin.overview.jars": "JAR",
  "admin.overview.storage": "ストレージ",
  "admin.overview.storageFreeOf": "空き / 全体 {total}（{percent}%）",
  "admin.overview.storageOk": "正常",
  "admin.overview.storageWarn": "残りわずか",
  "admin.overview.storageLow": "危険",
  "admin.overview.storageUnknown": "不明",
  "admin.overview.storageWarnsBelow": "空きが {percent}% を下回ると警告します",
  "admin.overview.storageWarnBelow": "空きが {percent}% を下回っています",
  "admin.overview.storageRefuseBelow":
    "空きが {percent}% を下回っています。スケジュールによるバックアップはスキップされます",
  "admin.overview.storageNotMeasured":
    "このストレージバックエンドでは測定しません",
  "admin.overview.storageNoReadingYet": "まだ測定値がありません",
  "admin.overview.storageNoReadingSince": "{time} 以降、測定値がありません",
  "admin.overview.storageLoading": "読み込み中…",
  "admin.overview.storageLoadError": "空き容量を読み込めませんでした",
  "admin.overview.fleet": "Worker一覧",
  "admin.overview.fleetWorker": "Worker",
  "admin.overview.fleetStatus": "ステータス",
  "admin.overview.fleetLoad": "負荷",
  "admin.overview.fleetHeartbeat": "ハートビート",
  "admin.overview.fleetEmpty": "登録されているWorkerがありません。",
  "admin.versions.subtitle":
    "バージョンカタログと共有サーバーダウンロード — プラットフォーム管理者専用",
  "admin.versions.loading": "バージョンカタログを読み込んでいます…",
  "admin.versions.loadError": "バージョンカタログを読み込めませんでした。",
  "admin.versions.catalog": "サーバー種類カタログ",
  "admin.versions.refreshAll": "すべてのカタログを更新",
  "admin.versions.refresh": "更新",
  "admin.versions.refreshing": "更新しています…",
  "admin.versions.type": "サーバーの種類",
  "admin.versions.count": "バージョン数",
  "admin.versions.latest": "最新",
  "admin.versions.empty": "カタログ化されたサーバーの種類がありません。",
  "admin.versions.typeError": "利用不可",
  "admin.versions.refreshedAll": "バージョン一覧を再読み込みします。",
  "admin.versions.refreshedOne": "カタログを更新しました: {type}",
  "admin.versions.refreshError": "カタログを更新できませんでした。",
  "admin.versions.jarPool": "サーバーダウンロード",
  "admin.versions.jarPoolCached": "ダウンロード済みJAR",
  "admin.versions.jarPoolSize": "合計サイズ",
  "admin.versions.gc": "ディスク容量を解放",
  "admin.versions.gcRunning": "実行しています…",
  "admin.versions.gcHint":
    "どのサーバーも使用していないダウンロード済みサーバーJARを削除します。",
  "admin.versions.gcDialog.title": "ディスク容量を解放しますか?",
  "admin.versions.gcDialog.body":
    "どのサーバーも使用していないダウンロード済みサーバーJARを削除します。次に必要になったときに再ダウンロードされます。",
  "admin.versions.gcDialog.confirm": "未使用ファイルを削除",
  "admin.versions.gcDone":
    "未使用のJAR {count} 個を削除し、{bytes} を解放しました。",
  "admin.versions.gcError": "ディスク容量を解放できませんでした。",
  "admin.versions.gcDoneWithFailures":
    "未使用のJAR {count} 個を削除し、{bytes} を解放しました。{failed} 個は削除できなかったため、次回の実行で再試行します。",
  "admin.versions.gcStoreNotOwned":
    "何も削除されていません。ストレージがこのダッシュボードのデータベースのものであることを、API が確認できませんでした。\nマウントがない、パスやバケットが違うなどでストレージが見つからない場合は、元に戻してから API を再起動してください。\n次の手順のあとは、このデータベースに記録されていないストレージ内のファイルが、API のクリーンアップですべて削除されます。このデータベースが所有すべきストレージで、他のダッシュボードが使っていない場合にだけ行ってください。\nストレージを使う他のすべての API を停止し、ストレージに mcsd-owner.json があれば削除してください。\nそのあと python -m mc_server_dashboard_api.store_claim_cli を実行し、この API を再起動してください。",
  "admin.communities.subtitle":
    "プラットフォーム上のすべてのコミュニティ。プロビジョニングは管理者専用で、セルフサービスでの作成には対応していません。",
  "admin.communities.loading": "コミュニティを読み込んでいます…",
  "admin.communities.loadError": "コミュニティを読み込めませんでした。",
  "admin.communities.empty": "まだコミュニティがありません。",
  "admin.communities.colName": "名前",
  "admin.communities.colId": "ID",
  "admin.communities.colMembers": "メンバー数",
  "admin.communities.colServers": "サーバー数",
  "admin.communities.colActions": "操作",
  "admin.communities.delete": "削除",
  "admin.communities.deleteTitle": "コミュニティを削除",
  "admin.communities.deleteBody":
    "コミュニティと、そのメンバー、ロール、プレイヤーグループを完全に削除します。この操作は元に戻せません。サーバーが残っているコミュニティは削除されません。",
  "admin.communities.deletePrompt":
    "確認のためコミュニティ名を入力してください:",
  "admin.communities.deleteConfirm": "コミュニティを削除",
  "admin.communities.deleted": "コミュニティを削除しました。",
  "admin.communities.deleteError": "コミュニティを削除できませんでした。",
  "admin.communities.deleteHasServers":
    "このコミュニティにはサーバーが残っています。先にサーバーを削除する必要があります。",
  "admin.communities.deleteNeedsEmpty": "先にサーバーを削除してください。",
  "admin.communities.servers": "サーバーを表示",
  "admin.communities.serversTitle": "{name} のサーバー",
  "admin.communities.serversHint":
    "表示されるのは各サーバーの名前と状態だけです。",
  "admin.communities.serversStepStop":
    "サーバーを停止し、停止して Worker から切り離されるまで待ちます。",
  "admin.communities.serversStepDelete":
    "サーバーを削除します。最新のバックアップと最終アーカイブはストレージに残ります。",
  "admin.communities.serversStepCommunity":
    "サーバーがなくなったら、コミュニティを削除します。",
  "admin.communities.serversLoading": "サーバーを読み込んでいます…",
  "admin.communities.serversLoadError": "サーバーを読み込めませんでした。",
  "admin.communities.serversEmpty":
    "サーバーは残っていません。コミュニティを削除できます。",
  "admin.communities.stopFinalSnapshotRefused":
    "ホストが再び最終スナップショットを拒否したため、サーバーは切り離されないままです。保存は自動で再試行され、時間をおいてもう一度停止するとすぐに再試行されます。保存せずに切り離すには、停止の権限を持つコミュニティのメンバーに依頼してください。",
  "admin.communities.colState": "状態",
  "admin.communities.tornHeld":
    "保留中: Worker {worker} がワールドの破損を検出しました。ワールドを復旧してから（STORAGE.md 4.7 節）、保留を解除してください。",
  "admin.communities.tornClear": "保留を解除",
  "admin.communities.tornCleared":
    "保留を解除しました。サーバーを再び起動できます。",
  "admin.communities.tornClearError": "保留を解除できませんでした。",
  "admin.communities.prev": "前へ",
  "admin.communities.next": "次へ",
  "admin.communities.range": "{total} 件中 {from}–{to}",
  "admin.communities.provision": "コミュニティをプロビジョニング",
  "admin.communities.provisionSubmit": "プロビジョニング",
  "admin.communities.dialogTitle": "コミュニティをプロビジョニング",
  "admin.communities.nameLabel": "コミュニティ名",
  "admin.communities.namePlaceholder": "例: Winter Server 2026",
  "admin.communities.ownerLabel": "初期オーナー",
  "admin.communities.ownerPlaceholder": "既存のアカウントを選択…",
  "admin.communities.ownerHint":
    "オーナーにはプリセットのOwnerロール（すべてのコミュニティ権限）が付与されます。",
  "admin.communities.usersLoadError": "ユーザー一覧を読み込めませんでした。",
  "admin.communities.usersTruncated":
    "{total} 人中、最初の {n} 人のユーザーを表示しています。",
  "admin.communities.provisioned": "コミュニティをプロビジョニングしました。",
  "admin.communities.errNameRequired": "コミュニティ名を入力してください。",
  "admin.communities.errOwnerRequired": "初期オーナーを選択してください。",
  "admin.communities.errNameTaken":
    "その名前のコミュニティはすでに存在します。",
  "admin.communities.errInvalidName": "そのコミュニティ名は無効です。",
  "admin.communities.errOwnerNotFound":
    "そのオーナーアカウントはもう存在しません。",
  "admin.communities.errGeneric":
    "コミュニティをプロビジョニングできませんでした。",

  "admin.workers.subtitle":
    "Workerはコントロールプレーン経由で自己登録します。メンテナンス前にサーバーを移すにはドレインしてください。",
  "admin.workers.loading": "Workerを読み込んでいます…",
  "admin.workers.loadError": "Workerを読み込めませんでした。",
  "admin.workers.empty": "登録されているWorkerがありません。",
  "admin.workers.colWorker": "Worker",
  "admin.workers.colStatus": "ステータス",
  "admin.workers.colVersion": "バージョン",
  "admin.workers.colDrivers": "ドライバ",
  "admin.workers.colLoad": "負荷",
  "admin.workers.colResources": "リソース",
  "admin.workers.colHeartbeat": "ハートビート",
  "admin.workers.apiVersion": "APIのバージョン: {version}",
  "admin.workers.otherRelease": "APIと別のリリース",
  "admin.workers.cpuCores": "c",
  "admin.workers.drain": "ドレイン",
  "admin.workers.undrain": "ドレイン解除",
  "admin.workers.drainedTag": "ドレイン済み",
  "admin.workers.drainDialogTitle": "Workerをドレイン",
  "admin.workers.drainDialogBody":
    "ドレインすると、このWorkerへの新規配置を停止し、稼働中のサーバーを最終スナップショットとともに停止して、別の場所で再起動できるようにします。",
  "admin.workers.drainConfirm": "Workerをドレイン",
  "admin.workers.undrainDialogTitle": "Workerのドレインを解除",
  "admin.workers.undrainDialogBody":
    "ドレインを解除すると、このWorkerは再び新規配置を受け入れられるようになります。",
  "admin.workers.undrainConfirm": "Workerのドレインを解除",
  "admin.workers.drained": "Workerをドレインしました。",
  "admin.workers.drainedCount":
    "Workerをドレインしました。{count} 台のサーバーを停止対象としてマークしました — 各サーバーが停止済み・未割り当てになるまでこのWorkerを接続したままにしてください。",
  "admin.workers.drainDialogConvergenceWarning.lead":
    "各サーバーが停止済み・未割り当てになる前にこのWorkerを停止すると、それらのサーバーは最終スナップショットを取れず、前回のスナップショット以降の変更が失われる可能性があります。",
  "admin.workers.drainDialogConvergenceWarning.connected":
    "停止と最終スナップショットは、Workerが接続している間のみ実行されます。",
  "admin.workers.drainDialogConvergenceWarning.keepUp":
    "このWorkerに割り当てられていたすべてのサーバーが停止済み・未割り当てになるまで、このWorkerを起動したままにしてください。各サーバーが停止したかどうかはサーバー一覧で確認してください。",
  "admin.workers.undrained": "Workerのドレインを解除しました。",
  "admin.workers.drainError": "Workerをドレインできませんでした。",
  "admin.workers.undrainError": "Workerのドレインを解除できませんでした。",
  "admin.workers.notice":
    "ドレインすると、Workerへの新規配置を停止します。稼働中のサーバーは最終スナップショットとともに停止され、別の場所で再起動できます。オフラインのWorkerは再接続時に自動的に再表示されます。",

  "admin.users.loading": "ユーザーを読み込んでいます…",
  "admin.users.loadError": "ユーザーを読み込めませんでした。",
  "admin.users.empty": "ユーザーがいません。",
  "admin.users.count": "アカウント",
  "admin.users.colUsername": "ユーザー名",
  "admin.users.colEmail": "メールアドレス",
  "admin.users.colStatus": "ステータス",
  "admin.users.colAdmin": "管理者",
  "admin.users.colCreated": "作成日時",
  "admin.users.you": "あなた",
  "admin.users.statusActive": "有効",
  "admin.users.statusDeactivated": "無効",
  "admin.users.adminYes": "管理者",
  "admin.users.adminNo": "—",
  "admin.users.prev": "‹ 前へ",
  "admin.users.next": "次へ ›",
  "admin.users.range": "{from}–{to} / {total}",
  "admin.users.deactivate": "無効化",
  "admin.users.reactivate": "再有効化",
  "admin.users.makeAdmin": "管理者にする",
  "admin.users.revokeAdmin": "管理者を解除",
  "admin.users.delete": "削除",
  "admin.users.deactivated": "ユーザーを無効化しました。",
  "admin.users.reactivated": "ユーザーを再有効化しました。",
  "admin.users.adminGranted": "プラットフォーム管理者を付与しました。",
  "admin.users.adminRevoked": "プラットフォーム管理者を解除しました。",
  "admin.users.deleted": "ユーザーを削除しました。",
  "admin.users.selfRevokeTitle": "自分自身の管理者権限を解除しますか?",
  "admin.users.selfRevokeBody":
    "自分自身のプラットフォーム管理者アクセスを解除しようとしています。直ちに管理エリアへのアクセスを失います。",
  "admin.users.selfRevokeConfirm": "自分の管理者権限を解除",
  "admin.users.deleteTitle": "ユーザーを削除",
  "admin.users.deleteBody":
    "アカウントを完全に削除します。確認のためユーザー名を入力してください。",
  "admin.users.deletePrompt": "ユーザー名",
  "admin.users.deleteConfirm": "ユーザーを削除",
  "admin.users.error.self_target":
    "この画面では自分自身のアカウントを操作できません。アカウントページから行ってください。",
  "admin.users.error.last_platform_admin":
    "最後の有効なプラットフォーム管理者に対して、管理者の解除、無効化、削除はできません。",
  "admin.users.error.owns_community":
    "このユーザーはコミュニティを所有しているため削除できません。",
  "admin.users.error.not_found": "そのユーザーはもう存在しません。",
  "admin.users.error.generic": "操作を完了できませんでした。",
  "admin.users.create": "ユーザーを作成",
  "admin.users.createTitle": "ユーザーを作成",
  "admin.users.createSubmit": "作成",
  "admin.users.createSubmitting": "作成しています…",
  "admin.users.created": "ユーザーを作成しました。",
  "admin.users.usernameLabel": "ユーザー名",
  "admin.users.emailLabel": "メールアドレス",
  "admin.users.passwordLabel": "パスワード",
  "admin.users.passwordHint":
    "16文字あれば長さは十分です。それより短い場合は、大文字小文字・数字・記号の混在が必要になることがあります。",

  "admin.audit.filterCommunity": "コミュニティ",
  "admin.audit.filterCommunityAll": "すべてのコミュニティ",
  "admin.audit.filterCommunityUnlisted": "一覧にないコミュニティ: {id}",
  "admin.audit.colCommunity": "コミュニティ",
  "admin.audit.communitiesTruncated":
    "{total} 件中、最初の {n} 件のコミュニティを表示しています。",

  "serverDetail.tab.plugins": "プラグイン",
  // Japanese has one invariant form for all three; the keys pair with the
  // English `{nouns}` / `{noun}` / `{Noun}`.
  "serverDetail.tab.mods": "Mod",
  "plugins.contentNoun.plural.plugins": "プラグイン",
  "plugins.contentNoun.plural.mods": "Mod",
  "plugins.contentNoun.singular.plugins": "プラグイン",
  "plugins.contentNoun.singular.mods": "Mod",
  "plugins.contentNoun.singularCap.plugins": "プラグイン",
  "plugins.contentNoun.singularCap.mods": "Mod",
  "plugins.loading": "{nouns}を読み込み中…",
  "plugins.loadError": "{nouns}を読み込めませんでした。",
  "plugins.noRead": "{nouns}を閲覧する権限がありません。",
  "plugins.empty": "{nouns}がインストールされていません。",
  "plugins.unsupported":
    "このサーバータイプはプラグインやModに対応していません。",
  "plugins.serverNotStopped":
    "{nouns}を管理するにはサーバーを停止してください。",
  "plugins.bedrockHint.text":
    "Bedrock 版のプレイヤーを参加させるには Floodgate も必要です。Floodgate-Spigot はプラグインカタログからワンクリックでインストールできます。jar を手動で入れる場合は以下からダウンロードしてください:",
  "plugins.bedrockHint.link": "GeyserMC ダウンロードページ",
  "plugins.col.name": "名前",
  "plugins.col.version": "バージョン",
  "plugins.col.source": "ソース",
  "plugins.col.side": "動作環境",
  "plugins.col.status": "状態",
  "plugins.col.size": "サイズ",
  "plugins.col.actions": "操作",
  "plugins.status.enabled": "有効",
  "plugins.status.disabled": "無効",
  "plugins.source.local": "ローカル",
  "plugins.source.modrinth": "Modrinth",
  "plugins.source.geyser": "GeyserMC",
  "plugins.source.unknown": "不明",
  "plugins.side.label": "動作環境",
  "plugins.side.apply": "適用",
  "plugins.side.server": "サーバー",
  "plugins.side.client": "クライアント",
  "plugins.side.both": "両方",
  "plugins.enable": "有効化",
  "plugins.disable": "無効化",
  "plugins.remove": "削除",
  "plugins.update": "更新",
  "plugins.install": "JARをアップロード",
  "plugins.browse": "Modrinthで検索",
  "plugins.downloadClientModpack": "クライアント用ModをDL",
  "plugins.downloadMrpack": ".mrpackをDL",
  "plugins.updateAvailable": "更新あり: ",
  "plugins.jarMissing": "ファイルなし",
  "plugins.removeDialog.title": "{name}を削除しますか？",
  "plugins.removeDialog.body": "この{noun}をサーバーから完全に削除します。",
  "plugins.removeDialog.confirm": "削除",
  "plugins.dependencies": "依存関係",
  "plugins.dependencies.loading": "依存関係を読み込み中…",
  "plugins.dependencies.empty": "依存関係なし。",
  "plugins.dependencies.count": "依存関係: {count} 件",
  "plugins.dependencies.required": "必須",
  "plugins.dependencies.optional": "オプション",
  "plugins.dependencies.incompatible": "非互換",
  "plugins.dependencies.embedded": "同梱",
  "plugins.dependencies.installed": "インストール済み",
  "plugins.dependencies.notInstalled": "なし",
  "plugins.dependencies.missing": "未インストール",
  "plugins.search.title": "Modrinthで検索",
  "plugins.search.placeholder": "プラグインやModを検索…",
  "plugins.search.empty": "結果がありません。",
  "plugins.search.count": "検索結果: {count} 件",
  "plugins.search.downloads": "ダウンロード",
  "plugins.search.by": "作者:",
  "plugins.search.install": "インストール",
  "plugins.search.installing": "インストール中…",
  "plugins.search.installed": "インストール済み",
  "plugins.search.update": "更新",
  "plugins.search.versions": "バージョン",
  "plugins.search.versionCount": "バージョン: {count} 件",
  "plugins.search.back": "検索に戻る",
  "plugins.enabled": "{Noun}を有効にしました。",
  "plugins.disabled": "{Noun}を無効にしました。",
  "plugins.removed": "{Noun}を削除しました。",
  "plugins.updated": "{Noun}を更新しました。",
  "plugins.installed": "{Noun}をインストールしました。",
  "plugins.sideUpdated": "{Noun}のサイドを更新しました。",
  "plugins.catalogInstalled": "Modrinthから{Noun}をインストールしました。",
  "plugins.error.alreadyExists":
    "同じ名前またはプロジェクトの{noun}がすでにインストールされています。",
  "plugins.error.notStopped":
    "{nouns}を管理するにはサーバーを停止してください。",
  "plugins.error.busy": "別の操作が進行中です。しばらくお待ちください。",
  "plugins.error.invalidPath":
    "無効なファイルです。{nouns}としてアップロードできるのは .jar ファイルのみです。",
  "plugins.error.inTheWay":
    "{noun}のファイルの妨げになっているものがあります。同じ名前のファイル・フォルダー・リンクか、{nouns}用フォルダーがあるべき場所にあるファイルです。後者の場合は、「ファイル」タブで移動または削除してから、もう一度お試しください。",
  "plugins.error.invalidFilename":
    "このファイル名は{noun}に使用できません。制御文字や / \\ を含まず、長すぎない名前に変更して、再度アップロードしてください。",
  "plugins.error.catalogInvalidFilename":
    "カタログのファイル名は{noun}に使用できません。別のバージョンを選んでください。",
  "plugins.error.tooLarge":
    "ファイルが大きすぎます。アップロードの上限は 512 MB です。",
  "plugins.error.catalogUpstreamFailed":
    "Modrinth に接続できませんでした。しばらくしてからもう一度お試しください。",
  "plugins.error.catalogNotFound":
    "Modrinth でプロジェクトまたはバージョンが見つかりませんでした。",
  "plugins.error.checksumMismatch":
    "ダウンロードの整合性チェックに失敗しました。もう一度お試しください。",
  "plugins.error.javaIncompatible":
    "この{noun}には Java {required} が必要ですが、このサーバーの Minecraft バージョンで動く Java は {server} までです。より古い Java 向けにビルドされた{noun}のバージョンを選んでください。",
  "plugins.error.unsupportedServerType":
    "このサーバータイプは{nouns}に対応していません。",
  "plugins.error.invalidSide": "このサーバータイプには無効なサイドです。",
  "plugins.error.invalidDisplayName":
    "このファイル名は{noun}の表示名に使用できません。.jar を除いた部分が1〜200文字になるようにファイル名を変更して、再度アップロードしてください。",
  "plugins.error.bedrockPortRangeExhausted":
    "Bedrock のポート範囲に空きポートがありません。しばらくしてからもう一度お試しください。",
  "plugins.error.seedFailed":
    "変更できませんでした: 以前のバックアップの復元、またはプラグインやModの変更が途中で中断しており、その続きを完了できませんでした。しばらくしてから再試行してください。解決しない場合は、プラットフォーム管理者にストレージの確認を依頼してください。",
  "plugins.error.bedrockPortTaken":
    "Bedrock ポートはすでに使用されています。もう一度お試しください。",
  "plugins.error.notFound":
    "{Noun}が見つかりません。削除された可能性があります。",
  "plugins.error.serverNotFound":
    "このサーバーはもう存在しないか、アクセスできなくなっています。",
  "plugins.error.jarMissing":
    "{noun}の保存済みファイルが見つかりません。{noun}を削除して、もう一度インストールしてください。",
  "plugins.error.jarsMissing":
    "次の{noun}の保存済みファイルが見つからないため、ダウンロードできませんでした: {names}。それぞれを削除して、もう一度インストールしてください。",
  "plugins.error.noCacheStore":
    "このダッシュボードのストレージには{noun}のキャッシュがないため、{nouns}のインストール・変更・ダウンロードはできません。プラットフォーム管理者に相談してください。",
  "plugins.error.storageUnavailable":
    "現在ストレージを利用できないため、操作を完了できませんでした。しばらくしてから再度お試しください。",
  "plugins.error.uploadBusy":
    "現在、確認中のアップロードが多すぎます。何もインストールされていません。しばらくしてから再度お試しください。",
  "plugins.error.catalogUnavailable":
    "バージョンカタログに接続できないため、サーバーのローダーのバージョンを確認できませんでした。しばらくしてからもう一度お試しください。",
  "plugins.error.downloadTooLarge":
    "クライアント用Modのサイズ ({size}) がブラウザでのダウンロード上限 (512 MiB) を超えています。",
  "plugins.error.downloadStepsOwed":
    "ダウンロードできませんでした: このサーバーのバックアップの復元、または{noun}の変更が完了していないため、{noun}の一覧が最新でない可能性があります。しばらくしてから再試行してください。サーバーを起動するか、復元をやり直すと完了します。",
  "plugins.error.generic": "エラーが発生しました。もう一度お試しください。",
  "plugins.validation.heading": "依存関係と互換性",
  "plugins.validation.ok": "問題は見つかりませんでした。",
  "plugins.validation.missingDep":
    "{mod} は {dependency}（{range}）を必要としますが、インストールされていません。",
  "plugins.validation.missingCatalogDep":
    "{mod} は {dependency} を必要としますが、インストールされていません。",
  "plugins.validation.missingDepDisabled":
    "{mod} は {dependency}（{range}）を必要としますが、インストール済みで無効になっています。",
  "plugins.validation.missingCatalogDepDisabled":
    "{mod} は {dependency} を必要としますが、インストール済みで無効になっています。",
  "plugins.validation.versionUnsatisfied":
    "{mod} は {dependency}（{range}）を必要としますが、インストール済みの {present} は条件を満たしません。",
  "plugins.validation.exclusiveRanges":
    "{mod} は {dependency}（{range}）を必要とします。ほかにこの範囲外のバージョンを必要とするものがあり、{dependency} は 1 つしか読み込まれません。インストール済み: {present}。",
  "plugins.validation.conflict": "{mod} は {other} と競合します。",
  "plugins.validation.mcMismatch":
    "{mod} は MC {serverVersion} に対応していません（対応: {modVersions}）。",
  "plugins.resolve.action": "依存関係を解決",
  "plugins.resolve.loading": "解決プランを計算中…",
  "plugins.resolve.title": "依存関係を解決",
  "plugins.resolve.plan": "解決プラン",
  "plugins.resolve.nothing": "必要な依存関係はすべて満たされています。",
  "plugins.resolve.importsHeading": "Modrinth からインストールします",
  "plugins.resolve.importItem": "{dependency} → {project} {version}",
  "plugins.resolve.satisfiedHeading": "解決済み",
  "plugins.resolve.satisfiedItem": "{dependency}",
  "plugins.resolve.needsEnableHeading": "インストール済みで無効",
  "plugins.resolve.needsEnableItem": "{plugin} — 一覧で有効にしてください。",
  "plugins.resolve.needsServerSideHeading":
    "クライアント専用でインストール済み",
  "plugins.resolve.needsServerSideItem":
    "{plugin} — 一覧の動作環境を「両方」にしてください。",
  "plugins.resolve.needsClientSideHeading": "サーバー専用でインストール済み",
  "plugins.resolve.needsOtherVersionHeading":
    "インストール済みのバージョンが範囲外",
  "plugins.resolve.needsOtherVersionItem":
    "{plugin} — {dependency} は {range} が必要です。一覧で更新するか、入れ替えてください。",
  "plugins.resolve.conflictsHeading": "競合によりブロック",
  "plugins.resolve.conflictItem":
    "{dependency} はインストールできません（他の{noun}と競合します）。",
  "plugins.resolve.unresolvableHeading": "解決できません",
  "plugins.resolve.unresolvableItem":
    "{dependency} — これを満たすためにインストールできる Modrinth バージョンがありません。",
  "plugins.resolve.unresolvableRangeItem":
    "{dependency}（{range}）— これを満たすためにインストールできる Modrinth バージョンがありません。",
  "plugins.resolve.exclusiveRangesItem":
    "{dependency}（{range}）— 必要なバージョンの範囲が互いに両立しません。すべてを満たすバージョンがありません。",
  "plugins.resolve.catalogDependency": "{dependency}（Modrinth の依存関係）",
  "plugins.resolve.manifestDependency": "{dependency}（JAR の依存関係）",
  "plugins.resolve.apply": "依存関係をインストール",
  "plugins.resolve.cancel": "キャンセル",
  "plugins.resolve.retry": "再試行",
  "plugins.resolve.applied": "依存関係をインストールしました。",
  "plugins.resolve.appliedWithFailures":
    "一部の依存関係をインストールできませんでした。",
  "communitySettings.roles.family.plugin": "プラグイン",
  "communitySettings.roles.code.plugin:read": "閲覧",
  "communitySettings.roles.code.plugin:manage": "管理",
  "communitySettings.audit.op.plugin:install": "プラグインをインストール",
  "communitySettings.audit.op.plugin:remove": "プラグインを削除",
  "communitySettings.audit.op.plugin:enable": "プラグインを有効化",
  "communitySettings.audit.op.plugin:disable": "プラグインを無効化",
  "communitySettings.audit.op.plugin:update": "プラグインを更新",
  "communitySettings.audit.op.plugin:set_side": "プラグインのサイドを設定",
  "communitySettings.audit.op.plugin:resolve": "プラグインの依存関係を解決",
  "communitySettings.audit.targetType.plugin": "プラグイン",

  "nav.resourcePacks": "リソースパック",
  "page.resourcePacks": "リソースパック",
  "resourcePacks.subtitle":
    "Minecraftサーバーで使用するリソースパックのアップロードと管理。",
  "resourcePacks.loading": "リソースパックを読み込んでいます…",
  "resourcePacks.loadError": "リソースパックを読み込めませんでした。",
  "resourcePacks.empty": "まだリソースパックがありません。",
  "resourcePacks.upload": "パックをアップロード",
  "resourcePacks.col.displayName": "名前",
  "resourcePacks.col.filename": "ファイル名",
  "resourcePacks.col.size": "サイズ",
  "resourcePacks.col.sha1": "SHA-1",
  "resourcePacks.col.uploaded": "アップロード日時",
  "resourcePacks.col.uploader": "アップロード者",
  "resourcePacks.download": "ダウンロード",
  "resourcePacks.delete": "削除",
  "resourcePacks.uploadDialog.title": "リソースパックをアップロード",
  "resourcePacks.uploadDialog.displayName": "表示名",
  "resourcePacks.uploadDialog.file": "ファイル（.zip）",
  "resourcePacks.uploadDialog.submit": "アップロード",
  "resourcePacks.uploadDialog.uploading": "アップロードしています…",
  "resourcePacks.uploaded": "リソースパックをアップロードしました。",
  "resourcePacks.deleted": "リソースパックを削除しました。",
  "resourcePacks.deleteDialog.title": "リソースパックを削除",
  "resourcePacks.deleteDialog.body":
    "リソースパックを完全に削除します。サーバーに割り当て済みのパックは削除できません。",
  "resourcePacks.deleteDialog.confirm": "パックを削除",
  "resourcePacks.deleteDialog.prompt": "削除を有効にするには表示名を入力",
  "resourcePacks.error.tooLarge":
    "ファイルサイズが256 MiBのアップロード上限を超えています。",
  "resourcePacks.error.uploadFailed":
    "リソースパックをアップロードできませんでした。",
  "resourcePacks.error.invalidFilename":
    "このファイル名はリソースパックに使用できません。制御文字や / \\ を含まず、長すぎない名前に変更して、再度アップロードしてください。",
  "resourcePacks.error.notZip":
    "リソースパックのファイル名は .zip で終わる必要があります。",
  "resourcePacks.error.invalidPack":
    "このファイルはリソースパックとして受け付けられませんでした。読み取り可能な ZIP ファイルで、有効な pack.mcmeta を含み、ファイルとフォルダーが合わせて 10,000 個以下、展開後のサイズが 512 MiB 以下である必要があります。",
  "resourcePacks.error.invalidDisplayName":
    "この表示名は使用できません。制御文字を含まない200文字以内の名前を入力してください。",
  "resourcePacks.error.deleteFailed": "リソースパックを削除できませんでした。",
  "resourcePacks.error.inUse":
    "このリソースパックは1つ以上のサーバーに割り当てられているため、削除できません。",
  "resourcePacks.error.gone": "そのリソースパックはもう存在しません。",
  "resourcePacks.error.noStore":
    "このダッシュボードのストレージにはリソースパックを保存できません。プラットフォーム管理者に相談してください。",
  "resourcePacks.error.downloadFailed":
    "リソースパックをダウンロードできませんでした。",
  "resourcePacks.error.storageUnavailable":
    "現在、リソースパックのストレージを利用できません。しばらくしてから再度お試しください。",
  "resourcePacks.error.uploadBusy":
    "現在、確認中のアップロードが多すぎます。リソースパックは保存されていません。しばらくしてから再度お試しください。",

  "serverDetail.resourcePack.heading": "リソースパック",
  "serverDetail.resourcePack.loadError":
    "リソースパックの割り当てを読み込めませんでした。",
  "serverDetail.resourcePack.none": "リソースパックが割り当てられていません。",
  "serverDetail.resourcePack.assign": "割り当て",
  "serverDetail.resourcePack.change": "変更",
  "serverDetail.resourcePack.remove": "解除",
  "serverDetail.resourcePack.name": "名前",
  "serverDetail.resourcePack.filename": "ファイル名",
  "serverDetail.resourcePack.size": "サイズ",
  "serverDetail.resourcePack.sha1": "SHA-1",
  "serverDetail.resourcePack.url": "公開URL",
  "serverDetail.resourcePack.urlCopied": "コピーしました！",
  "serverDetail.resourcePack.required": "必須",
  "serverDetail.resourcePack.notRequired": "任意",
  "serverDetail.resourcePack.prompt": "プロンプト",
  "serverDetail.resourcePack.promptNone": "なし",
  "serverDetail.resourcePack.notAtRest":
    "リソースパックの設定を変更するにはサーバーを停止してください。",
  "serverDetail.resourcePack.assigned": "リソースパックを割り当てました。",
  "serverDetail.resourcePack.unassigned":
    "リソースパックの割り当てを解除しました。",
  "serverDetail.resourcePack.assignError":
    "リソースパックを割り当てできませんでした。",
  "serverDetail.resourcePack.gone":
    "リソースパックかサーバーがもう存在しないか、パックの割り当てがすでに解除されています。",
  "serverDetail.resourcePack.unassignError":
    "リソースパックの割り当てを解除できませんでした。",
  "serverDetail.resourcePack.storageUnavailable":
    "現在、サーバーのファイルストレージを利用できません。しばらくしてから再度お試しください。",
  "serverDetail.resourcePack.assignDialog.title": "リソースパックを割り当て",
  "serverDetail.resourcePack.assignDialog.select": "リソースパック",
  "serverDetail.resourcePack.assignDialog.selectPlaceholder": "パックを選択…",
  "serverDetail.resourcePack.assignDialog.require":
    "リソースパックを必須にする",
  "serverDetail.resourcePack.assignDialog.prompt":
    "カスタムプロンプト（プレイヤーに表示）",
  "serverDetail.resourcePack.assignDialog.submit": "割り当て",
  "serverDetail.resourcePack.assignDialog.loading": "パックを読み込んでいます…",
  "serverDetail.resourcePack.assignDialog.empty":
    "利用可能なパックがありません。",
  "serverDetail.resourcePack.removeDialog.title": "リソースパックを解除",
  "serverDetail.resourcePack.removeDialog.body":
    "このサーバーからリソースパックの割り当てを解除しますか？",
  "serverDetail.resourcePack.removeDialog.confirm": "解除",

  "serverDetail.worker.heading": "Worker",
  "serverDetail.worker.label": "このサーバーを実行するWorker",
  "serverDetail.worker.automatic": "自動",
  "serverDetail.worker.option": "{id}（{status}、サーバー {load}）",
  "serverDetail.worker.notConnected": "{id}（未接続）",
  "serverDetail.worker.hintAutomatic":
    "「自動」では、起動のたびにシステムがWorkerを選びます。",
  "serverDetail.worker.hintPinned":
    "Workerを指定したサーバーはそのWorkerでのみ起動し、そのWorkerが未接続・ドレイン中・空きなしの間は起動が拒否されます。",
  "serverDetail.worker.hintAdmins":
    "この設定はプラットフォーム管理者にのみ表示されます。",
  "serverDetail.worker.apply": "適用",
  "serverDetail.worker.saved": "Workerの設定を保存しました。",
  "serverDetail.worker.notAtRest":
    "Workerを変更するにはサーバーを停止してください。",
  "serverDetail.worker.loadError": "Workerの設定を読み込めませんでした。",

  "permissions.denied": "この操作を行う権限がありません。",
  "permissions.loadError": "権限を読み込めませんでした。",
  "permissions.deniedNamed": "不足している権限: {permission}",
  "permissions.ceiling":
    "自分が持っていない権限は付与できません: {permissions}",

  "errorBoundary.title": "問題が発生しました",
  "errorBoundary.body":
    "予期しないエラーが発生しました。ページを再読み込みすると復旧することがあります。",
  "errorBoundary.reload": "ページを再読み込み",

  "format.secondsAgo": "{value}秒前",
  "format.minutesAgo": "{value}分前",
  "format.hoursAgo": "{value}時間前",
  "motd.add": "MOTD を追加",
  "motd.label": "MOTD",
  "motd.rawLabel": "§ コード付きの MOTD",
  "motd.toolbar": "MOTD の書式",
  "motd.hint":
    "Minecraft のサーバー一覧でサーバー名の下に表示されます（最大 2 行）。文字を選択して色や書式を選んでください。何も選択していないときは、次に入力する文字に適用されます。",
  "motd.rawHint":
    "保存されている形のまま、§ コード付きで表示しています。ボタンはカーソル位置にコードを挿入します。",
  "motd.dropsCodes":
    "この MOTD には、テキスト欄で表示できないコード（16 進カラーの §x など）が含まれています。ここで編集するとそれらは失われます。残すには「コードで編集」を使ってください。",
  "motd.reset": "リセット",
  "motd.raw": "コードで編集",
  "motd.preview": "サーバー一覧のプレビュー",
  "motd.format.bold": "太字",
  "motd.format.italic": "斜体",
  "motd.format.underlined": "下線",
  "motd.format.strikethrough": "取り消し線",
  "motd.format.obfuscated": "難読化（ランダムな文字）",
  "motd.color.black": "黒",
  "motd.color.dark_blue": "濃い青",
  "motd.color.dark_green": "濃い緑",
  "motd.color.dark_aqua": "濃い水色",
  "motd.color.dark_red": "濃い赤",
  "motd.color.dark_purple": "濃い紫",
  "motd.color.gold": "金",
  "motd.color.gray": "灰",
  "motd.color.dark_gray": "濃い灰",
  "motd.color.blue": "青",
  "motd.color.green": "緑",
  "motd.color.aqua": "水色",
  "motd.color.red": "赤",
  "motd.color.light_purple": "薄い紫",
  "motd.color.yellow": "黄",
  "motd.color.white": "白",
} as const;
