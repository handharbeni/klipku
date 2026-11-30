# Roadmap peningkatan format video Klipku

Prioritas pertama adalah membuat framing yang dipilih pengguna terlihat sebelum ekspor dan konsisten pada MP4. Kelima preset sudah tersedia. Pekerjaan dimulai dari geometri sumber, validasi, dan kontrak preview, lalu dilanjutkan dengan kontrol framing per format dan alur ekspor beberapa versi.

Estimasi di bawah menggunakan hari kerja efektif untuk satu engineer yang menangani UI, backend, dan QA. Ini usulan perencanaan berdasarkan kode saat ini. Kalibrasi ulang setelah baseline dan kumpulan video uji tersedia.

## Status implementasi di branch petrel

- **M0.** Geometri sumber dinormalisasi untuk rotasi dan sample aspect ratio. Blur BG memakai Fit pada kedua dimensi. API memvalidasi format, resolusi, split Gaming, dan koordinat crop. Smoke test memeriksa dimensi, SAR, dan audio pada kelima preset.
- **M1.** Preview editor menggunakan rencana framing dari backend. Playhead dan subtitle memakai susunan segmen ekspor, termasuk hook. Tombol **Cek hasil render** menghasilkan frame FFmpeg dengan caption dan watermark. Cek hasil render menganalisis draft yang belum punya cache hingga 120 detik atau 12 segmen, dengan batas waktu 12 detik untuk analisis. Editor menandai framing sementara bila analisis tidak menghasilkan data.
- **M2.** Face 9:16 punya Fit, crop manual, serta koreksi dan reset pada shot yang sudah dianalisis. Gaming punya Gameplay Utuh, pilihan urutan panel, fallback Gameplay Saja, dan analisis facecam per segmen. Render dan ekspor varian menghitung ulang cache Gaming kompilasi lama yang belum punya data per segmen.
- **M3.** Blur BG, Square, dan Landscape menyimpan pilihan framing per format. Kontrol mencakup Fit, Fill, posisi, zoom, warna latar solid atau blur, dan pengaturan blur sesuai preset.
- **M4.** Editor mengantrekan beberapa pasangan format dan resolusi dari satu revisi klip. Tiap varian punya progres, pembatalan, retry, dan unduhan. Output dari varian lain tetap tersedia saat sebuah varian gagal atau dibatalkan.
- **Stabilitas.** Updater memerlukan checksum yang terverifikasi. Antrean menolak render atau retry ganda saat job sesi masih aktif. Status sesi merangkum kegagalan dari semua klip.

Verifikasi lokal mencakup perbandingan frame untuk kelima format, smoke test di Docker, dan ekspor tiga rasio dari editor Web. Validasi installer Windows/macOS, benchmark 2K/4K, serta penilaian framing pada rekaman podcast dan gameplay sungguhan masih menjadi pekerjaan QA rilis. Tracking dinamis di dalam shot tetap menjadi iterasi lanjutan.

## Baseline sebelum implementasi

| Area | Kondisi saat ini | Dampak dan prioritas |
| --- | --- | --- |
| Preview | Gaming manual punya canvas dua panel. Mode lain memakai video sumber, kelas CSS rasio, dan overlay UI. Hint editor menyebut posisi wajah dan layout dua orang baru terlihat setelah render. | P0. Pengguna perlu melihat hasil keputusan auto sebelum ekspor, termasuk setelah seek atau trim. [Editor](../ui/app.js#L1193) |
| Geometri sumber | Probe membaca dimensi stream dan frame rate. Metadata rotasi dan sample aspect ratio belum dibaca. | P0. Uji footage HP yang diputar via metadata dan input anamorfik. Crop, tracking, dan tampilan browser harus memakai sistem koordinat yang sama. [Probe](../backend/proc.py#L85) |
| Validasi | Bulk Gaming membatasi split ke 25–60%. Patch klip memeriksa ID format dan membersihkan crop, tetapi menyimpan split dan resolusi dari payload tanpa validasi setara. | P0. Samakan kontrak jalur pembuatan sesi, patch, bulk, dan render. Split di luar rentang dapat menghasilkan tinggi panel invalid. [API klip](../backend/server.py#L513) · [Bulk Gaming](../backend/server.py#L577) |
| Face 9:16 | YuNet menghasilkan kelompok wajah per shot. Dua wajah berdekatan masuk satu frame. Dua wajah berjauhan bisa dibagi vertikal. Shot tanpa wajah memakai crop sebelumnya atau tengah. | P1. Tambahkan preview keputusan per shot dan koreksi manual. Wajah bergerak dalam satu shot perlu diuji sebelum menjanjikan tracking dinamis. [Tracking](../backend/tracking.py#L303) |
| Gaming | Auto mencari facecam statis dan menggeser crop gameplay dalam batas tertentu. Saat facecam tak ditemukan, bagian atas menampilkan crop tengah-atas. Pada kompilasi, facecam terakhir yang terdeteksi dipakai untuk seluruh klip. | P1. Fallback perlu terlihat. Facecam yang berpindah antarsegmen dan HUD di tepi perlu kasus uji khusus. [Renderer](../backend/render.py#L84) · [Analisis](../backend/pipeline.py#L381) |
| Blur BG | Foreground di-scale ke lebar penuh lalu di-overlay di tengah. Background diberi blur tetap dan sedikit digelapkan. | P0. Foreground 360×800 menjadi 720×1600 pada kanvas 720×1280. Bagian atas dan bawah terpotong, padahal preset menjanjikan video utuh. Gunakan fit berdasarkan kedua dimensi. [Renderer](../backend/render.py#L141) |
| Square | 1:1, memakai center crop atau wajah dominan. | P1. Butuh Fit utuh dan framing manual untuk obrolan grup, slide, serta sumber portrait. [Renderer](../backend/render.py#L128) |
| Landscape | Fit dan pad ke 16:9. | P1. Pertahankan Fit sebagai default. Tambahkan Fill dan framing manual untuk sumber 4:3 atau portrait. [Renderer](../backend/render.py#L138) |
| Pengujian | Smoke pipeline mencakup lima format dengan sumber sintetis horizontal dan ekspor 720p. Self-test memeriksa dimensi Gaming 1080p melalui graph simulasi. | P0. Tambah pemeriksaan geometri dan frame hasil. Status sukses dan file yang ada belum memastikan komposisi benar. [Smoke test](../scripts/smoke_pipeline.py) · [Self-test](../backend/selftest.py#L70) |

Pemeriksaan lokal menjalankan graph produksi tanpa tracking untuk lima format pada sumber sintetis 640×360, 360×640, dan 360×800, masing-masing satu frame pada ukuran keluaran preset 720p. Semua 15 kombinasi berhasil diproses FFmpeg. Temuan Blur BG berasal dari geometri filter. Pemeriksaan ini belum menjalankan ekspor MP4 lengkap, editor, model wajah, atau installer lintas platform.

## Milestone dan urutan pengerjaan

| Milestone | Hasil yang bisa dicoba | Estimasi | Dependensi |
| --- | --- | ---: | --- |
| M0. Baseline dan perbaikan geometri | Blur BG menjaga frame utuh. Input format dan split konsisten. Fixtures tersedia. | 3–5 hari | — |
| M1. Preview sesuai ekspor | Pengguna bisa mengecek framing kelima preset sebelum render final. | 5–8 hari | M0 |
| M2. Face 9:16 dan Gaming | Pengguna bisa memperbaiki keputusan auto per shot serta melindungi gameplay. | 6–10 hari | Kontrak layout M1 |
| M3. Blur BG, Square, dan Landscape | Fit, Fill, serta pilihan latar sesuai kebutuhan tiap format. | 4–6 hari | Kontrak layout M1 |
| M4. Ekspor varian dan kesiapan rilis | Satu klip dapat diekspor ke beberapa rasio dan lolos matriks QA. | 5–8 hari | M2 dan M3 |

Total estimasi 23–37 hari kerja efektif jika dikerjakan berurutan. M2 dan M3 bisa berjalan paralel setelah kontrak layout stabil. M0–M1 menjadi rilis pertama dan menghasilkan perbaikan yang bisa dipakai tanpa menunggu fitur ekspor varian.

### M0. Baseline dan perbaikan geometri

- Catat baseline waktu tracking dan ekspor pada klip 30 detik di 720p dan 1080p. Rekam OS, versi engine, konfigurasi encoder, CPU, durasi, dan kategori sumber. Uji 2K dan 4K sebagai pemeriksaan terpisah.
- Bangun fixture sintetis dengan grid koordinat dan penanda empat sudut. Lengkapi dengan sampel referensi untuk satu wajah, dua wajah, tanpa wajah, gameplay HUD, dan facecam berpindah.
- Tentukan dimensi tampilan sumber setelah koreksi rotasi dan rasio piksel. Pakai geometri yang sama untuk preview, sampling tracking, dan FFmpeg. Uji supaya koreksi orientasi tidak diterapkan dua kali.
- Perbaiki Blur BG dengan foreground Fit ke lebar dan tinggi. Background tetap memenuhi kanvas. Pusatkan foreground dan gunakan dimensi yang kompatibel dengan encoder.
- Validasi format, resolusi, bilangan finite, posisi crop, dan split pada semua jalur tulis. Pertahankan ID preset dan beri default aman ketika membuka data lama. Gunakan pesan yang menjelaskan nilai yang bisa diperbaiki pengguna.
- **Lulus jika** penanda keempat sudut tetap terlihat pada foreground Blur BG untuk 16:9, 9:16, dan 9:20. Fixture rotasi dan SAR tampil tegak serta proporsional. Split 25%, 40%, dan 60% valid. Payload invalid mendapat respons 4xx yang jelas. Sesi lama dapat dibuka dan dirender ulang.

### M1. Preview sesuai ekspor

- Bentuk rencana layout di backend dari metadata sumber, format, resolusi, rentang segmen, crop manual, dan analisis wajah. Setiap bagian timeline memuat kotak sumber, kotak tujuan, jenis isi latar, serta posisi overlay yang relevan. Gunakan rencana yang sama di renderer dan editor. Satukan pembulatan ukuran dan posisi piksel.
- Mulai preview dengan compositing ringan untuk drag dan seek. Saat tracking belum selesai, beri label **Framing sementara**, lalu perbarui saat analisis siap. Sediakan **Cek hasil render** untuk frame FFmpeg di timestamp pilihan, dengan caption dan watermark. Gunakan resolusi preview yang proporsional dengan output.
- Sertakan versi analisis, identitas sumber, susunan timeline, dan revisi pengaturan dalam kunci cache yang sesuai. Abaikan respons preview dari revisi lama. Simpan revisi yang dipakai oleh setiap job sehingga perubahan editor di tengah render terlihat sebagai perubahan yang belum diekspor.
- Cocokkan timestamp lokal dengan waktu sumber untuk trim, hook awal, dan kompilasi. Tampilkan batas aman overlay sebagai panduan visual yang bisa dimatikan. Pertahankan posisi playhead saat preset diganti.
- **Lulus jika** batas panel dan crop pada preview render berbeda maksimal 2 piksel pada resolusi pembanding untuk fixture berpenanda. Pergantian shot, seek, trim, dan susun ulang kompilasi menampilkan framing yang tepat. Caption, judul, dan watermark masuk area yang sama pada preview render dan ekspor.

### M2. Framing Face 9:16 dan Gaming

| Backlog | Pengerjaan | Penerimaan |
| --- | --- | --- |
| F1. Face Auto | Pertahankan satu frame saat dua wajah muat. Gunakan split saat berjauhan. Beri penanda segmen dengan wajah meragukan atau absen. | Sampel satu wajah, dua wajah dekat, dua wajah berjauhan, tanpa wajah, dan cut cepat menghasilkan keputusan sesuai anotasi QA. |
| F2. Koreksi framing | Sediakan Center, Auto, dan crop manual per shot. Tambahkan reset ke Auto. Uji perpindahan posisi dalam shot dengan smoothing, dead zone, dan batas laju sebagai iterasi setelah koreksi manual stabil. | Perubahan satu shot tidak menggeser shot lain. Crop manual tersimpan setelah editor dibuka kembali. Reset mengembalikan keputusan auto. |
| G1. Facecam Auto | Nilai confidence per segmen. Tawarkan layout Gameplay Utuh saat facecam tidak terdeteksi dan tampilkan alasan fallback. Untuk kompilasi, simpan hasil facecam tiap bagian. | Fixture facecam kiri, kanan, pindah antarbagian, dan tanpa kamera memakai layout yang sesuai. |
| G2. Gaming manual | Pertahankan dua kotak drag/resize. Tambahkan pilihan susunan atas/bawah, preset tinggi panel yang cepat dipilih, serta mode Fit gameplay agar HUD terlihat. Pertahankan crop yang stabil saat split berubah. | Preview dan ekspor sama pada split 25/40/60. Pada mode Fit, penanda HUD di keempat sisi terlihat. Crop yang diterapkan ke sesi memberi ringkasan cakupan, dapat melewati klip dengan override, dan memicu render ulang hanya jika dipilih pengguna. |

Fokus pengembangan Face adalah headroom, stabilitas framing, dan pemilihan layout. Deteksi pembicara aktif berbasis audio masuk backlog lanjutan setelah evaluasi kasus multiwajah. Fokus Gaming adalah menjaga informasi gameplay saat crop vertikal terlalu sempit.

### M3. Kontrol Blur BG, Square, dan Landscape

| Format | Kontrol yang diusulkan | Penerimaan |
| --- | --- | --- |
| Blur BG | Foreground Fit sebagai default. Beri kekuatan blur dan dimming yang terbatas, kontrol posisi vertikal, serta opsi latar solid. | Empat sudut foreground terlihat di posisi default. Sumber yang sudah 9:16 tetap utuh. Caption kontras pada contoh latar terang dan gelap. |
| Square | Auto Face, Fill, dan Fit dengan latar. Tambah pan dan zoom manual, serta panduan area aman untuk caption. Gunakan komponen framing Face yang sudah tersedia. | Adegan grup bisa dipertahankan utuh melalui Fit. Crop manual tidak keluar batas sumber. Konten portrait memenuhi output sesuai mode yang dipilih. |
| Landscape | Fit dengan pad sebagai default. Tambah Fill, pan manual, serta pilihan latar solid atau blur untuk footage portrait. | Footage 16:9 tetap proporsional. Footage 4:3 dan portrait memakai bar dalam Fit dan crop terkontrol dalam Fill. Semua output tetap 16:9. |

Simpan pengaturan tiap format saat pengguna bolak-balik mengganti preset. Tampilkan dimensi piksel aktual di pilihan ekspor, misalnya 1080×1920, 1080×1080, atau 1920×1080.

### M4. Ekspor varian dan kesiapan rilis

- Biarkan satu klip memiliki beberapa varian format dan resolusi dari timeline yang sama. Pakai ulang sumber, transkrip, dan analisis wajah yang kompatibel. Simpan konfigurasi dan status tiap varian, termasuk saat salah satu dibatalkan atau gagal.
- Antrekan render dengan batas konkurensi sesuai baseline mesin. Tawarkan retry per varian dan tampilkan progres nyata. Gunakan nama yang memuat format dan resolusi, file sementara, dan penggantian output secara atomik.
- Pastikan unduhan Web dan pembukaan folder Desktop masuk jalur QA. Uji build Windows x64, macOS arm64/x64, dan Docker Web sesuai jalur distribusi proyek.
- **Lulus jika** satu klip dapat menghasilkan versi 9:16, 1:1, dan 16:9. Membatalkan satu varian membersihkan file parsial dan versi lain tetap tersedia. Membuka ulang sesi lama mempertahankan akses ke ekspor yang sudah ada.

## Matriks QA dan target rilis

| Lapisan | Cakupan minimum | Pemeriksaan |
| --- | --- | --- |
| Geometri | Lima format × empat preset ukuran. Sumber 16:9, 9:16, 9:20, 1:1, 4:3, rotasi metadata, SAR nonpersegi | Dimensi dengan ffprobe, SAR 1:1, orientasi, rasio, crop dalam batas, dan tanpa peregangan |
| Susunan konten | Face single/dual/no-face, Gaming auto/manual/no-cam, Blur BG portrait tinggi, Square grup, Landscape portrait | Penanda posisi dalam snapshot dan penilaian framing pada fixture beranotasi |
| Timeline dan overlay | Trim, kompilasi, hook awal, caption mati/hidup, judul dan watermark, teks panjang | Cek frame awal/tengah/akhir dan sekitar cut. Target sinkronisasi audio-video maksimum 1 frame pada fixture CFR bertanda |
| Persistensi | Data lama, buka ulang editor, pergantian preset berulang, edit saat render, retry, cancel | Konfigurasi dan hasil bisa ditelusuri ke revisi yang benar. File lama dapat dibuka dan file parsial dibersihkan |
| Performa | Klip 30 detik pada 720p/1080p, cek 2K/4K, bandingkan cache dingin dan hangat | Ukur waktu preview pertama, latensi perubahan crop, render, memori, dan ukuran file. Kalibrasi target lewat baseline M0 |

Target awal untuk diterima tim adalah 100% kasus geometri wajib lulus, minimal 90% shot auto dinilai dapat dipakai pada sampel QA beranotasi, dan p95 respons drag preview di bawah 100 ms pada mesin acuan. Definisikan shot yang dapat dipakai sebagai subjek utama terlihat utuh atau HUD yang dibutuhkan terlihat sesuai layout. Laporkan hasil per kategori agar agregat tidak menyembunyikan regresi pada footage yang sulit. Tandai regresi median render 720p/1080p di atas 15% terhadap baseline untuk ditinjau sebelum rilis.

## Pembagian kerja di empat panel

| Panel | Fokus | Keluaran pertama |
| --- | --- | --- |
| Atas kiri | Backend render dan geometri | Kontrak layout, normalisasi metadata sumber, perbaikan foreground Blur BG |
| Atas kanan | Editor dan preview | Preview frame, status analisis, seek, dan kontrol framing |
| Bawah kiri | Tracking dan Gaming | Fixture beranotasi, keputusan fallback, dan facecam per segmen |
| Bawah kanan | QA dan integrasi | Matriks fixture, pemeriksaan ffprobe, dan regresi Desktop/Web |

Sepakati kontrak layout, contoh fixture, dan kriteria lulus M0 sebelum perubahan UI dan tracking digabung. Gunakan revisi kode yang sama ketika membandingkan frame preview, ekspor, dan baseline. Setelah lima format lolos M1, tinjau bersama tiga contoh pengguna utama, yaitu podcast dua pembicara, gameplay dengan HUD tepi, dan presentasi yang seluruh frame-nya harus terlihat.

## Backlog pengembangan setelah format stabil

- Status antrean yang membedakan tracking, render, retry, dan sesi dengan hasil sebagian. Tampilkan pesan pemulihan yang spesifik untuk sumber, analisis, dan encoder.
- Indikator biaya waktu dan penyimpanan untuk ekspor 2K/4K. Ukur manfaat encoder perangkat keras per platform sebelum menambahkan pilihan.
- Preset framing per jenis konten dan fungsi menyalin pengaturan ke klip terpilih setelah alur override stabil.
- Audit keyboard dan fokus di editor crop, label pembaca layar untuk kontrol format, serta mode kerja yang tetap nyaman di layar kecil.
