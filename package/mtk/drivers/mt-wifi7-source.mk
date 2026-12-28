# mt_wifi7 and mt_hwifi are built from the same source and binary bundle.
PKG_FILE_DEPENDS+=$(CURDIR)/../mt-wifi7-source.mk
MTK_WIFI7_ARCHIVE:=mtk-r4-wifi-f5bd1d7389c8
PKG_VERSION:=24.10.20261104
PKG_SOURCE_URL:=https://raw.githubusercontent.com/MedyMa/immortalwrt-mt798x-25.12/main/dl
PKG_SOURCE:=$(MTK_WIFI7_ARCHIVE)-src.tar.xz
PKG_HASH:=3afc9471cd5acd18c5dbf232c3842ae18ad197dba70fa8c9ba27f3f6779e6bb5
PKG_BIN_SOURCE:=$(MTK_WIFI7_ARCHIVE)-bin.tar.xz

define Download/r4-wifi-bin
  FILE:=$(PKG_BIN_SOURCE)
  URL:=$(PKG_SOURCE_URL)
  HASH:=2b6aadce7441cb396f2abc25a803538d924b205ae45ff69b95b89db9861c3533
endef
