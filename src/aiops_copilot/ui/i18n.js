/* UI translations. English is the source language and stays the default; Turkish is chosen with the EN/TR
 * switch (or the browser language) and remembered in localStorage.
 *
 * How it works: the pages are rendered in English, then every text node and the placeholder/title/aria-label
 * attributes are looked up here (exact match after trimming, then the patterns below). Data such as root
 * causes, labels, names and model output never matches an entry, so it stays as it is. Elements with the
 * class "rc", "clip", "mono" or "chip", and <pre>/<code>, are never touched.
 * A new English string in app.js needs an entry in TR (or a pattern) to be translated. */
(() => {
  "use strict";
  const KEY = "aiops.lang";
  let lang = "en";
  try { lang = localStorage.getItem(KEY) || ""; } catch { /* private mode */ }
  if (lang !== "en" && lang !== "tr") lang = (navigator.language || "").toLowerCase().startsWith("tr") ? "tr" : "en";

  const TR = {
    // shell
    "Overview": "Genel bakış", "Operations": "Operasyon", "Incidents": "Incident'lar", "Alerts": "Alert'ler",
    "Analysis": "Analiz", "Reports": "Raporlar", "Models": "Modeller", "Knowledge": "Bilgi bankası",
    "Integrations": "Entegrasyonlar", "Inputs": "Girişler", "Collectors": "Collector'lar", "Actions": "Aksiyonlar",
    "Notifications": "Bildirimler", "Live": "Canlı", "Sign out": "Çıkış", "Loading…": "Yükleniyor…",
    "Community": "Topluluk", "Menu": "Menü", "Sections": "Bölümler",
    "Integrations are configured in the Helm values and shown here read-only.":
      "Entegrasyonlar Helm values ile ayarlanır, burada salt okunur gösterilir.",
    "Cloud off": "Bulut kapalı", "Alertmanager unreachable": "Alertmanager'a ulaşılamıyor", "Pulling alerts": "Alert'ler çekiliyor",
    // overview
    "Detailed report →": "Ayrıntılı rapor →", "Open incidents": "Açık incident'lar", "Waiting for approval": "Onay bekleyen",
    "Fixes verified": "Doğrulanan düzeltmeler", "Root cause accuracy": "Kök neden doğruluğu", "Time to analysis": "Analiz süresi",
    "median": "medyan", "no actions configured": "tanımlı aksiyon yok", "Needs attention": "İlgilenilmesi gerekenler",
    "All incidents →": "Tüm incident'lar →", "When": "Ne zaman", "Alert": "Alert", "Target": "Hedef", "Root cause": "Kök neden",
    "Confidence": "Güven", "State": "Durum", "Nothing open. All incidents are resolved.": "Açık incident yok, hepsi çözüldü.",
    "Incidents per day": "Günlük incident sayısı", "No incidents yet": "Henüz incident yok", "Top root causes": "En sık kök nedenler",
    "all working": "hepsi çalışıyor", "a recent run failed": "son çalıştırmalardan biri başarısız", "no votes yet": "henüz oy yok",
    // reports
    "← Overview": "← Genel bakış", "Fix accuracy": "Düzeltme doğruluğu", "Rated by operators": "Operatörlerin oyladığı",
    "Time to analysis (p50)": "Analiz süresi (p50)", "Cloud usage": "Bulut kullanımı", "Answered without a model": "Model olmadan yanıtlanan",
    "Alert noise removed": "Azaltılan alert gürültüsü", "Who answered": "Kim yanıtladı", "Latency per stage": "Aşama başına süre",
    "Root causes by category": "Kategoriye göre kök nedenler", "Accuracy by category": "Kategoriye göre doğruluk",
    "Category": "Kategori", "Rated": "Oylanan", "Is the confidence honest?": "Güven skoru dürüst mü?",
    "Average confidence the copilot reported, grouped by how operators rated the root cause. A well calibrated copilot is confident when right and unsure when wrong.":
      "Copilot'un bildirdiği ortalama güven, operatörlerin kök neden oyuna göre gruplanmış. İyi ayarlanmış bir copilot haklıyken emin, yanılırken kararsızdır.",
    "Local or cloud": "Yerel mi bulut mu", "Answered locally": "Yerelde yanıtlanan",
    "Cloud use per month": "Aylık bulut kullanımı", "Month": "Ay", "Cloud asked": "Buluta sorulan",
    "Local model": "Yerel model", "No model": "Modelsiz",
    "The goal: the cloud is asked less every month while root cause accuracy holds.":
      "Hedef: kök neden doğruluğu korunurken buluta her ay daha az sorulması.",
    "Local only (data must stay inside)": "Yalnızca yerel (veri içeride kalmalı)", "Cloud second opinion asked": "Buluttan ikinci görüş istenen",
    "Cloud agreed with local result": "Bulutun yerel sonuca katıldığı", "Alerts deduplicated": "Tekrarı atılan alert'ler",
    "Answered by": "Yanıtlayan", "Root cause ": "Kök neden ", "Fix": "Düzeltme", "Avg confidence": "Ort. güven", "p50 total": "p50 toplam",
    "Stage": "Aşama", "Waiting in queue": "Kuyrukta bekleme", "Collect context": "Bağlam toplama", "Log summary + signals": "Log özeti + sinyaller",
    "Local AI": "Yerel YZ", "Cloud AI": "Bulut YZ", "Rules": "Kurallar", "Memory": "Hafıza", "Patch / PR / notify": "Yama / PR / bildirim",
    "Total": "Toplam", "deterministic": "kural tabanlı", "verified fix, no model": "doğrulanmış düzeltme, model yok",
    // incidents
    "All": "Tümü", "All categories": "Tüm kategoriler", "Search alert, workload, root cause…": "Alert, workload, kök neden ara…",
    "Status": "Durum", "Took": "Süre", "Vote": "Oy", "not rated": "oylanmadı",
    "No incidents match. Trigger a scenario (make scenario-oom) or send an alert to /webhook/alertmanager.":
      "Eşleşen incident yok. Bir senaryo çalıştırın (make scenario-oom) ya da /webhook/alertmanager adresine alert gönderin.",
    // incident detail
    "← Incidents": "← Incident'lar", "Acknowledge": "Üstlen", "Resolve": "Çözüldü", "Reopen": "Yeniden aç",
    "Possible prompt injection: some collected text reads like instructions to a model. Automatic steps are off for this incident; details are in the notes.":
      "Olası prompt injection: toplanan metinlerden bazıları modele verilmiş talimat gibi görünüyor. Bu incident'ta otomatik adımlar kapalı; ayrıntılar notlarda.",
    "No root cause": "Kök neden yok", "Main evidence": "Ana kanıtlar", "No matching runbook.": "Eşleşen runbook yok.",
    "Pull request:": "Pull request:", "Did the fix work?": "Düzeltme işe yaradı mı?", "Was this right?": "Bu doğru muydu?",
    "Correct": "Doğru", "Partly": "Kısmen", "Wrong": "Yanlış", "Your name": "Adınız", "Save": "Kaydet",
    "What was the real cause or the fix that worked? (optional)": "Gerçek neden ya da işe yarayan düzeltme neydi? (isteğe bağlı)",
    "Details": "Ayrıntılar", "Analysis details": "Analiz ayrıntıları", "evidence score, routing, memory": "kanıt skoru, yönlendirme, hafıza",
    "Evidence score": "Kanıt skoru", "independent of what the model says about itself": "modelin kendisi hakkında söylediğinden bağımsız",
    "Model": "Model", "Source": "Kaynak", "Route": "Yönlendirme", "Runbook": "Runbook", "All evidence": "Tüm kanıtlar",
    "Why this confidence": "Bu güvenin nedeni", "Notes": "Notlar", "Learned resolution": "Öğrenilmiş çözüm",
    "Similar verified incidents given to the model": "Modele verilen benzer doğrulanmış incident'lar",
    "Signals and context": "Sinyaller ve bağlam", "Signal": "Sinyal", "Detail": "Ayrıntı", "Weight": "Ağırlık",
    "No deterministic signal.": "Kural tabanlı sinyal yok.", "Log patterns (Drain3)": "Log kalıpları (Drain3)", "Count": "Sayı",
    "Template": "Kalıp", "Metrics": "Metrikler", "Metric": "Metrik", "Last": "Son", "Max": "Maks",
    "Infrastructure, database and network": "Altyapı, veritabanı ve ağ", "Finding": "Bulgu", "Traces": "Trace'ler",
    "Operation": "İşlem", "Errors": "Hatalar", "Fails in": "Hata yeri", "Sample": "Örnek", "Recent changes": "Son değişiklikler",
    "Collector errors": "Collector hataları", "Cloud second opinion": "Bulut ikinci görüşü", "Took ": "Süre ",
    "Said": "Söylediği", "Agrees with local": "Yerel sonuca katılıyor", "Masking": "Maskeleme", "Exactly what was sent": "Gönderilenin tamamı",
    "Deep investigation": "Derin inceleme", "Engine": "Motor", "Used": "Kullanıldı", "no, previous result kept": "hayır, önceki sonuç korundu",
    "yes": "evet", "no": "hayır", "Response time and model calls": "Yanıt süresi ve model çağrıları", "Model calls": "Model çağrıları",
    "Tokens in/out": "Token giriş/çıkış", "No model was called (rules only).": "Model çağrılmadı (yalnızca kurallar).",
    "labels and annotations": "etiketler ve açıklamalar", "Grouped alerts": "Gruplanan alert'ler", "Timeline": "Zaman çizelgesi",
    "No audit events.": "Audit kaydı yok.", "What did you do? (optional)": "Ne yaptınız? (isteğe bağlı)",
    "Fix applied, start watching": "Düzeltme uygulandı, izlemeye başla", "Approve and run": "Onayla ve çalıştır", "Reject": "Reddet",
    "Note for the audit log (optional)": "Audit kaydı için not (isteğe bağlı)", "Action": "Aksiyon", "Parameters": "Parametreler",
    "Decided": "Karar", "Result": "Sonuç", "storm": "fırtına", "approval": "onay", "allow-listed": "izin listesinde",
    "Thanks, rating saved": "Teşekkürler, oy kaydedildi", "Pick a rating or write a comment": "Bir oy seçin ya da yorum yazın",
    "Watching for the problem to come back": "Sorunun tekrarlanıp tekrarlanmadığı izleniyor", "Actions ran": "Aksiyonlar çalıştı",
    "Rejected": "Reddedildi", "Proposed change": "Önerilen değişiklik",
    // alerts
    "Everything the inputs received, including duplicates and resolved notifications":
      "Girişlerin aldığı her şey; tekrarlar ve çözüldü bildirimleri dahil",
    "All inputs": "Tüm girişler", "Received": "Alındı", "Severity": "Önem", "What happened": "Ne oldu", "Labels": "Etiketler",
    "Incident": "Incident", "No alerts received yet.": "Henüz alert gelmedi.",
    // integrations
    "Where alerts come from": "Alert'lerin geldiği yerler", "How": "Nasıl", "Filters": "Filtreler", "Credentials": "Kimlik bilgileri",
    "Last error": "Son hata", "No input configured.": "Tanımlı giriş yok.", "none": "yok",
    "Read-only sources the copilot asks for evidence on every incident": "Copilot'un her incident'ta kanıt istediği salt okunur kaynaklar",
    "Tools": "Araçlar", "Built in": "Yerleşik", "Reads": "Okuduğu", "Where": "Nerede", "Only for": "Yalnızca", "Look back": "Geriye bakış",
    "not used yet": "henüz kullanılmadı", "failed on the latest incident": "son incident'ta hata verdi",
    "worked on the latest incident": "son incident'ta çalıştı", "Error": "Hata", "Earlier": "Önceki",
    "What the copilot may ask your delivery systems to do": "Copilot'un teslimat sistemlerinizden isteyebileceği işler",
    "Autonomy level": "Otonomi seviyesi", "Approver role": "Onaylayan rol", "can approve and reject": "onaylayabilir ve reddedebilir",
    "Auto-approved steps": "Otomatik onaylı adımlar", "none: every step waits": "yok: her adım onay bekler",
    "Verify after actions": "Aksiyon sonrası doğrulama", "lab environment": "lab ortamı", "nothing waiting": "bekleyen yok",
    "open the incidents": "incident'ları aç", "Analyse and notify": "Analiz et ve bildir", "Also open pull requests": "Ayrıca pull request aç",
    "Also plan actions; a person approves each run": "Ayrıca aksiyon planla; her çalıştırmayı bir kişi onaylar",
    "Also run allow-listed steps without waiting": "Ayrıca izin listesindeki adımları beklemeden çalıştır",
    "Calls": "Çağırdığı", "Used by": "Kullanan", "no runbook names this action": "bu aksiyonu kullanan runbook yok",
    "Approval": "Onay", "always asks a person": "her zaman bir kişiye sorar", "Runs": "Çalıştırmalar", "none yet": "henüz yok",
    "No action configured. Remediation stays a proposed patch or pull request.":
      "Tanımlı aksiyon yok. Düzeltme önerilen yama ya da pull request olarak kalır.",
    "Who hears about incidents, and when": "Incident'lardan kimin, ne zaman haberdar olduğu", "Send test": "Test gönder",
    "Goes to": "Gittiği yer", "Events": "Olaylar", "Delivered": "Teslim",
    "No notification channel configured: incidents are only logged.": "Tanımlı bildirim kanalı yok: incident'lar yalnızca kaydedilir.",
    // models, knowledge
    "Local models are tried in order; the cloud is asked only when the local evidence is weak":
      "Yerel modeller sırayla denenir; bulut yalnızca yerel kanıt zayıfken sorulur",
    "Configured": "Tanımlı", "Name": "Ad", "No local model (rules only)": "Yerel model yok (yalnızca kurallar)",
    "second opinion": "ikinci görüş", "cloud": "bulut", "off": "kapalı", "Accuracy by answering model": "Yanıtlayan modele göre doğruluk",
    "Success": "Başarı", "Avg tokens in": "Ort. giriş token", "Avg tokens out": "Ort. çıkış token", "No model calls yet": "Henüz model çağrısı yok",
    "LLM gateway usage": "LLM gateway kullanımı", "Provider": "Sağlayıcı", "Requests": "İstekler",
    "Every model call goes through Agentgateway.": "Tüm model çağrıları Agentgateway üzerinden geçer.", "Avg latency": "Ort. gecikme", "Tokens in": "Giriş token", "Tokens out": "Çıkış token", "Cost": "Maliyet",
    "Totals since the gateway started.": "Gateway başladığından beri toplamlar.",
    "No requests through the gateway yet": "Gateway üzerinden henüz istek yok",
    "gateway metrics unreachable": "gateway metriklerine ulaşılamıyor",
    "Root causes and fixes the copilot learned from verified incidents and operator ratings":
      "Copilot'un doğrulanmış incident'lardan ve operatör oylarından öğrendiği kök nedenler ve düzeltmeler",
    "Worked": "İşe yaradı", "Failed": "Başarısız", "Answer from memory": "Hafızadan yanıt", "Updated": "Güncellendi", "not yet": "henüz değil",
    "Nothing learned yet. Mark a fix as applied on an incident; after the verification window it shows up here.":
      "Henüz öğrenilen bir şey yok. Bir incident'ta düzeltmeyi uygulandı olarak işaretleyin; doğrulama süresinden sonra burada görünür.",
    // status and badge words
    "open": "açık", "acknowledged": "üstlenildi", "resolved": "çözüldü", "firing": "aktif", "watching": "izleniyor",
    "worked": "işe yaradı", "failed": "başarısız", "succeeded": "başarılı", "awaiting approval": "onay bekliyor", "approved": "onaylandı",
    "running": "çalışıyor", "rejected": "reddedildi", "skipped": "atlandı", "critical": "kritik", "warning": "uyarı", "info": "bilgi",
    "correct": "doğru", "partial": "kısmen", "wrong": "yanlış", "queued": "kuyrukta", "analysed": "analiz edildi", "grouped": "gruplandı",
    "deduplicated": "tekrar", "just now": "az önce", "ok": "tamam", "local": "yerel", "local_only": "yalnızca yerel",
    "max": "maks", "Collectors:": "Collector'lar:", "changes": "değişiklikler", "changes, state": "değişiklikler, durum",
    "metrics": "metrikler", "logs": "loglar", "traces": "trace'ler", "logs, metrics": "loglar, metrikler",
    "logs, problems": "loglar, problemler",
    // audit timeline events
    "alert received": "alert alındı", "llm called": "LLM çağrıldı", "route decided": "yönlendirme belirlendi",
    "escalation called": "derin inceleme çağrıldı", "analysis done": "analiz tamamlandı", "actions planned": "aksiyonlar planlandı",
    "notify": "bildirim", "sent": "gönderildi", "action": "aksiyon", "action approved": "aksiyon onaylandı",
    "action rejected": "aksiyon reddedildi", "action run": "aksiyon çalıştı", "fix applied": "düzeltme uygulandı",
    "status changed": "durum değişti", "fix verified": "düzeltme doğrulandı", "feedback": "geri bildirim",
    "cloud called": "bulut çağrıldı", "memory hit": "hafızadan yanıt", "notification test": "bildirim testi",
    // login
    "Sign in · AIOps Copilot": "Giriş · AIOps Copilot",
    "Sign in with your account or your directory (LDAP / Active Directory) user.":
      "Hesabınızla ya da dizin (LDAP / Active Directory) kullanıcınızla giriş yapın.",
    "User name": "Kullanıcı adı", "Password": "Parola", "Sign in": "Giriş yap",
    "Wrong user name or password.": "Kullanıcı adı ya da parola yanlış.",
    "Sign-in is not available right now. Try again later.": "Giriş şu anda kullanılamıyor. Daha sonra tekrar deneyin.",
    "Run the waiting actions now? They change the system through the configured tools.":
      "Bekleyen aksiyonlar şimdi çalıştırılsın mı? Tanımlı araçlar üzerinden sistemi değiştirirler.",
  };

  // Whole HTML fragments (strings with markup inside), used through t() in app.js.
  const TR_HTML = {
    note_values: 'Helm values içinde <code>{path}</code> altında tanımlıdır (bkz. <code>{doc}</code>). Değiştirmek için oradan düzenleyip <code>helm upgrade</code> çalıştırın; bu sayfa yalnızca gösterir. Secret değerleri Secret içinde kalır: yalnızca değişken adları gösterilir, pod\'da tanımlıysa yeşil nokta vardır.',
    note_level: 'Aksiyonlar ancak otonomi seviyesi 2\'den itibaren çalışır (<code>policy.autonomy_level</code>). Bu seviyede listelenir ama hiç planlanmaz.',
    plan_from: '<span class="chip">{runbook}</span> runbook\'undan. Adımlar tanımlı araçlarla sırayla çalışır; hata veren bir adım kalanları durdurur.',
    plan_role: '{role} rolü gerekir. Her karar audit kaydına yazılır.',
  };

  // Strings with numbers or names in them: [pattern on the English text, Turkish with $1, $2 ...].
  const P = [
    [/^(\d+) min ago$/, "$1 dk önce"], [/^(\d+) h ago$/, "$1 sa önce"],
    [/^(\d+) incidents analysed · (\d+) alerts received$/, "$1 incident analiz edildi · $2 alert alındı"],
    [/^(\d+) acknowledged$/, "$1 üstlenildi"], [/^(\d+) actions configured$/, "$1 aksiyon tanımlı"],
    [/^(\d+) watching · (\d+) failed$/, "$1 izleniyor · $2 başarısız"],
    [/^(\d+) correct · (\d+) partial · (\d+) wrong$/, "$1 doğru · $2 kısmen · $3 yanlış"],
    [/^(\S+) answered without a model · (\S+) alert noise removed$/, "$1 model olmadan yanıtlandı · $2 alert gürültüsü azaltıldı"],
    [/^(\d+)\s*inputs$/, "$1 giriş"], [/^(\d+)\s*collectors$/, "$1 collector"], [/^(\d+)\s*actions$/, "$1 aksiyon"],
    [/^(\d+)\s*channels$/, "$1 kanal"], [/^inputs$/, "giriş"], [/^collectors$/, "collector"], [/^actions$/, "aksiyon"], [/^channels$/, "kanal"],
    [/^(\d+) alerts received$/, "$1 alert alındı"], [/^(\d+) with errors$/, "$1 tanesinde hata var"], [/^(\d+) failing$/, "$1 tanesi hata veriyor"],
    [/^autonomy level (\d+)$/, "otonomi seviyesi $1"], [/^(\d+) sent$/, "$1 gönderildi"],
    [/^Accuracy, latency and model use over (\d+) incidents$/, "$1 incident üzerinden doğruluk, süre ve model kullanımı"],
    [/^(\d+) acknowledged · (\d+) resolved$/, "$1 üstlenildi · $2 çözüldü"], [/^(\d+) of (\d+) incidents$/, "$2 incident'tan $1"],
    [/^(\d+) second opinions · (\d+) agreed$/, "$1 ikinci görüş · $2 tanesi katıldı"], [/^(\d+) from verified memory$/, "$1 tanesi doğrulanmış hafızadan"],
    [/^(\d+) alerts folded into open incidents$/, "$1 alert açık incident'lara katıldı"], [/^(\d+) failed · (\d+) watching$/, "$1 başarısız · $2 izleniyor"],
    [/^(\d+) shown$/, "$1 gösteriliyor"], [/^(\d+) labels$/, "$1 etiket"], [/^(\d+) received$/, "$1 alındı"],
    [/^(\d+) more under Analysis details below\.$/, "$1 tanesi daha aşağıda, Analiz ayrıntıları bölümünde."],
    [/^(\d+) signals · (\d+) log patterns · (\d+) metrics( · (\d+) collector errors)?$/, (m, a, b, c, d, e) => `${a} sinyal · ${b} log kalıbı · ${c} metrik${d ? ` · ${e} collector hatası` : ""}`],
    [/^(\d+) audit events$/, "$1 audit kaydı"], [/^(\d+) min · timeout (\S+) s$/, "$1 dk · zaman aşımı $2 sn"],
    [/^failed in (\d+) of the last (\d+) incidents, last$/, "son $2 incident'ın $1 tanesinde hata, en son"],
    [/^(\d+) sent · $/, "$1 gönderildi · "], [/^(\d+) sent · 0 failed$/, "$1 gönderildi · 0 başarısız"], [/^(\d+) failed$/, "$1 başarısız"],
    [/^· last$/, "· en son"], [/^last$/, "en son"], [/^Fired$/, "Tetiklenme"], [/^· received$/, "· alınma"],
    [/^(\d+) sent ·$/, "$1 gönderildi ·"],
    [/^Analysed once; (\d+) more alerts joined this incident\. The list is under Grouped alerts below\.$/, "Bir kez analiz edildi; $1 alert daha bu incident'a katıldı. Liste aşağıda, Gruplanan alert'ler bölümünde."],
    [/^Grouped alerts$/, "Gruplanan alert'ler"], [/^(\d+) · key (.+)$/, "$1 · anahtar $2"],
    [/^Level (\d+)( · dry run)?$/, (m, n, d) => `Seviye ${n}${d ? " · deneme modu" : ""}`],
    [/^Test sent to (.+)$/, "Test gönderildi: $1"], [/^Failed: (.+)$/, "Başarısız: $1"], [/^Could not load: (.+)$/, "Yüklenemedi: $1"],
    [/^Marked (\w+)$/, (m, s) => `${TR[s] || s} olarak işaretlendi`], [/^(\d+) step failed$/, "$1 adım başarısız"],
    [/^After you apply the fix, the copilot watches for (\d+) h\. (.*)$/, "Düzeltmeyi uyguladıktan sonra copilot $1 saat izler. Sorun geri gelmez ve alert çözülürse bu kök nedeni ve düzeltmeyi öğrenir; aynı sorunu bir dahaki sefere modele sormadan hafızadan yanıtlar."],
    [/^Watching until (.+); (\d+) checks without recurrence\.$/, "$1 tarihine kadar izleniyor; $2 kontrolde tekrar yok."],
    [/^applied$/, "uygulandı"], [/^by$/, "·"],
    [/^Fired (.+) · received$/, "Tetiklenme $1 · alınma"], [/^Fired · received$/, "Tetiklenme · alınma"],
    [/^Kubernetes events \((\d+)\)$/, "Kubernetes olayları ($1)"], [/^Ratings \((\d+)\)$/, "Oylar ($1)"],
    [/^(\d+) names replaced · (\d+) secrets removed$/, "$1 isim değiştirildi · $2 secret çıkarıldı"],
    [/^Learned: worked (\d+)× · failed (\d+)× · not trusted yet$/, "Öğrenilen: $1 kez işe yaradı · $2 kez başarısız · henüz güvenilmiyor"],
    [/^Learned: worked (\d+)× · failed (\d+)× · answered from memory from now on$/, "Öğrenilen: $1 kez işe yaradı · $2 kez başarısız · artık hafızadan yanıtlanıyor"],
    [/^Cloud is asked when min\(confidence, evidence score\) < (\S+)\.$/, "Bulut, min(güven, kanıt skoru) < $1 olduğunda sorulur."],
    [/^(\S+) · (\S+) · evidence (\S+)$/, "$1 · $2 · kanıt $3"], [/^p95 (.+) · max (.+)$/, "p95 $1 · maks $2"],
    [/^Lab: (.+)$/, "Lab: $1"], [/^LIVE: (.+)$/, "CANLI: $1"], [/^error in (\d+) of (\d+)$/, "$2 incident'ın $1 tanesinde hata"],
  ];

  const SKIP = new Set(["SCRIPT", "STYLE", "PRE", "CODE"]);
  const SKIP_CLS = ["rc", "clip", "mono", "chip", "values"];

  function tr(text) {
    if (lang === "en") return null;
    const core = text.trim();
    if (!core) return null;
    let out = TR[core];
    if (out === undefined) {
      for (const [re, rep] of P) {
        if (re.test(core)) { out = core.replace(re, rep); break; }
      }
    }
    if (out === undefined || out === core) return null;
    const lead = text.match(/^\s*/)[0], trail = text.match(/\s*$/)[0];
    return lead + out + trail;
  }

  function skipped(el) {
    for (let e = el; e && e !== document.body; e = e.parentElement) {
      if (SKIP.has(e.tagName) || (e.classList && SKIP_CLS.some((c) => e.classList.contains(c)))) return true;
    }
    return false;
  }

  function translate(root) {
    if (lang === "en" || !root) return;
    if (root.nodeType === Node.TEXT_NODE) {
      if (!skipped(root.parentElement)) { const v = tr(root.nodeValue); if (v !== null) root.nodeValue = v; }
      return;
    }
    if (root.nodeType !== Node.ELEMENT_NODE || skipped(root)) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, {
      acceptNode: (n) => (n.nodeType === Node.ELEMENT_NODE && skipped(n) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    for (let n = root; n; n = walker.nextNode()) {
      if (n.nodeType === Node.TEXT_NODE) {
        const v = tr(n.nodeValue); if (v !== null) n.nodeValue = v;
      } else {
        for (const a of ["placeholder", "title", "aria-label"]) {
          const cur = n.getAttribute(a);
          if (cur) { const v = tr(cur); if (v !== null) n.setAttribute(a, v); }
        }
      }
    }
  }

  // t(): for strings app.js builds itself (HTML fragments with markup, confirm dialogs).
  function t(key, vars = {}, fallback = "") {
    let s = lang === "tr" ? (TR_HTML[key] || TR[key]) : null;
    if (!s) s = fallback || key;
    return s.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? vars[k] : m));
  }

  function setLang(l) {
    try { localStorage.setItem(KEY, l); } catch { /* private mode */ }
    location.reload();
  }

  function mountSwitch(container) {
    if (!container) return;
    const sel = document.createElement("select");
    sel.className = "lang"; sel.setAttribute("aria-label", "Language");
    sel.innerHTML = '<option value="en">EN</option><option value="tr">TR</option>';
    sel.value = lang;
    sel.onchange = () => setLang(sel.value);
    container.appendChild(sel);
  }

  document.documentElement.lang = lang;
  const origConfirm = window.confirm.bind(window);
  window.confirm = (msg) => origConfirm(tr(msg) || msg);

  function start() {
    mountSwitch(document.getElementById("langbox"));
    if (lang === "en") return;
    document.title = tr(document.title) || document.title;
    translate(document.body);
    new MutationObserver((muts) => {
      for (const m of muts) {
        if (m.type === "characterData") translate(m.target);
        else m.addedNodes.forEach((n) => translate(n));
      }
    }).observe(document.body, { childList: true, subtree: true, characterData: true });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();

  window.I18N = { lang, t, translate, setLang };
})();
