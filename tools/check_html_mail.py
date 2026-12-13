"""Exercise the actual web client and its CSP with a synthetic mail in headless Edge."""
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from web_access import FILES, Viewer, Request

CHECK = b"""
window.addEventListener("load",()=>{
  $("#startup").hidden=true; main.hidden=false; main.classList.add("reading");
  const body=element("div","","body formatted");
  reader.append(body);
  const sample=`<html><head><style>.banner{color:#ff6600;background-image:url(/pixel)}</style></head>
    <body><table width="720" cellpadding="8"><tr><td class="banner" colspan="2">Newsletter</td></tr>
    <tr><td style="background:#def">Links</td><td>Rechts</td></tr></table>
    <img src="cid:test" width="17" onload="alert(1)"><img src="${location.origin}/pixel">
    <script>throw 1</script><form><input></form><iframe></iframe></body></html>`;
  const images={test:"data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="};
  let blocked=false;
  const frame=formatMail(sample,images,false,()=>blocked=true);
  body.append(frame);
  setTimeout(()=>{
    const doc=frame.contentDocument, banner=doc.querySelector(".banner");
    const ok=blocked && banner && banner.colSpan===2 && doc.defaultView.getComputedStyle(banner).color==="rgb(255, 102, 0)"
      && doc.images.length===1 && doc.images[0].naturalWidth===1 && doc.images[0].width===17
      && !doc.querySelector("script,input,form,iframe,[onload]") && !document.querySelector(".banner")
      && doc.documentElement.scrollWidth<=frame.clientWidth && frame.clientWidth>200;
    if (!ok) { document.title="HTML-FAIL"; return; }
    let reads=0;
    request=async path=>{
      if(path==="/list") return {total:1,rows:[{key:"test",sent:1,size:10,subject:"Test"}]};
      reads++;
      return {html:sample.replaceAll("/pixel","/image"),images,body:"Text",files:[],sent:1,size:10,folder:"INBOX",
        archived:[true,false,null][reads-1]};
    };
    const open=()=>openMail({key:"test"},document.createElement("button"));
    loadList().then(()=>{
      const row=$(".row");
      row.click();
      row.dispatchEvent(new MouseEvent("click",{detail:2}));
      row.dispatchEvent(new MouseEvent("dblclick",{detail:2}));
    }).then(()=>setTimeout(async()=>{
      const current=()=>reader.querySelector("iframe");
      if (current()?.contentDocument.images[1]?.naturalWidth!==1) return;
      const before=current().contentDocument;
      if (!$(".archiveStatus").textContent.includes("Archiviert")) return;
      if (reads!==1 || !mailDialog.matches(":modal") || mailDialog.offsetWidth!==innerWidth ||
          mailDialog.offsetHeight!==innerHeight) return;
      $("#closeMail").click();
      if (!mailDialog.open || mailDialog.matches(":modal") || current().contentDocument!==before) return;
      $(".maximizeMail").click();
      mailDialog.dispatchEvent(new Event("cancel",{cancelable:true}));
      if (!mailDialog.open || mailDialog.matches(":modal")) return;
      $("#remoteImages").click();
      await open();
      if ($(".archiveStatus").textContent!=="Nicht archiviert") return;
      setTimeout(async()=>{
        if (current()?.contentDocument.images.length!==1) return;
        $("#showHtml").click();
        await open();
        if ($(".archiveStatus").textContent!=="Archivstatus unbekannt") return;
        if (!current() && reader.querySelector(".body").textContent==="Text") document.title="HTML-PASS";
        $("#showHtml").click();
        $("#remoteImages").click();
      },300);
    },400));
  },600);
});
"""

if __name__ == "__main__":
    edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
    FILES["app.js"] = FILES["app.js"].rstrip().removesuffix(b"start();") + CHECK
    hits = []
    class TestHandler(Request):
        def dispatch(self):
            if self.path == "/image":
                from base64 import b64decode
                return self.reply(200, b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="), "image/gif")
            if self.path == "/pixel":
                hits.append(self.path)
                return self.reply(404)
            if self.path.startswith("/profile"):
                return self.result([])
            return super().dispatch()

    with Viewer(None, "127.0.0.1", 0) as server, tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        server.RequestHandlerClass = TestHandler
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for width in (1250, 560):
            output = subprocess.check_output([str(edge), "--headless", "--no-first-run", "--disable-gpu",
                "--disable-background-networking", "--user-data-dir="+profile, f"--window-size={width},850",
                "--virtual-time-budget=2500", "--dump-dom", server.url], timeout=35)
            assert b"<title>HTML-PASS</title>" in output and not hits, (output[:350], hits)
            print("HTML OK", width)
        server.shutdown()
