/** @file
  Open-source UEFI HII scaled bitmap font driver ("sysfont2x" .. "sysfont8x").

  Registers 2x..8x integer-scaled 8x19 narrow ASCII HII font packages into
  HiiDatabaseDxe for QcomModulePkg LinuxLoader DrawUI rendering on platforms
  whose stock uefi.elf does not ship a proprietary FontDxe binary.

  SPDX-License-Identifier: LicenseRef-PABL-FB-NonCommercial
**/

#include <Uefi.h>
#include <Uefi/UefiInternalFormRepresentation.h>
#include <Library/BaseLib.h>
#include <Library/BaseMemoryLib.h>
#include <Library/DebugLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/UefiBootServicesTableLib.h>
#include <Protocol/HiiDatabase.h>

#include "Edk2Ascii8x19.h"

#define PABL_FONT_MIN_SCALE  2U
#define PABL_FONT_MAX_SCALE  8U
#define PABL_FONT_CTRL_COUNT 31U

STATIC CONST EFI_GUID mPablScaledFontPkgListGuid = {
  0x4f8b9c12, 0x7a3e, 0x4d56, { 0x9b, 0x21, 0x6c, 0x4e, 0x8a, 0x10, 0xf3, 0xd5 }
};

STATIC CONST CHAR16 * CONST mScaledFontNames[PABL_FONT_MAX_SCALE - PABL_FONT_MIN_SCALE + 1U] = {
  L"sysfont2x",
  L"sysfont3x",
  L"sysfont4x",
  L"sysfont5x",
  L"sysfont6x",
  L"sysfont7x",
  L"sysfont8x"
};

STATIC
UINT32
ComputeScaledFontPkgSize (
  IN UINT32        Scale,
  IN CONST CHAR16  *FontName
  )
{
  UINT32 HdrSize;
  UINT32 GlyphBytes;
  UINT32 GlyphBlockSize;

  HdrSize    = (UINT32)(OFFSET_OF (EFI_HII_FONT_PACKAGE_HDR, FontFamily) + StrSize (FontName));
  GlyphBytes = Scale * (EDK2_GLYPH_HEIGHT * Scale);

  GlyphBlockSize =
    (PABL_FONT_CTRL_COUNT * (UINT32)sizeof (EFI_HII_GIBT_DUPLICATE_BLOCK)) +
    (UINT32)OFFSET_OF (EFI_HII_GIBT_GLYPHS_DEFAULT_BLOCK, BitmapData) +
    (EDK2_ASCII_COUNT * GlyphBytes) +
    (UINT32)sizeof (EFI_HII_GIBT_DUPLICATE_BLOCK) +
    1U;

  return HdrSize + GlyphBlockSize;
}

STATIC
UINT8 *
EmitScaledFontPkg (
  IN OUT UINT8     *Dst,
  IN     UINT32    Scale,
  IN CONST CHAR16  *FontName
  )
{
  UINT32                        NameBytes;
  UINT32                        HdrSize;
  UINT32                        PkgSize;
  EFI_HII_FONT_PACKAGE_HDR      *PkgHdr;
  UINT8                         *Ptr;
  UINT32                        Idx;
  EFI_HII_GIBT_DUPLICATE_BLOCK  DupBlk;
  UINT16                        GlyphCount;
  UINT32                        SrcY;
  UINT32                        DstX;
  UINT32                        RepY;
  UINT8                         ScaledRow[PABL_FONT_MAX_SCALE];

  NameBytes = (UINT32)StrSize (FontName);
  HdrSize   = (UINT32)(OFFSET_OF (EFI_HII_FONT_PACKAGE_HDR, FontFamily) + NameBytes);
  PkgSize   = ComputeScaledFontPkgSize (Scale, FontName);

  PkgHdr                    = (EFI_HII_FONT_PACKAGE_HDR *)Dst;
  PkgHdr->Header.Length     = PkgSize;
  PkgHdr->Header.Type       = EFI_HII_PACKAGE_FONTS;
  PkgHdr->HdrSize           = HdrSize;
  PkgHdr->GlyphBlockOffset  = HdrSize;
  PkgHdr->Cell.Width        = (UINT16)(EDK2_GLYPH_WIDTH * Scale);
  PkgHdr->Cell.Height       = (UINT16)(EDK2_GLYPH_HEIGHT * Scale);
  PkgHdr->Cell.OffsetX      = 0;
  PkgHdr->Cell.OffsetY      = 0;
  PkgHdr->Cell.AdvanceX     = (INT16)(EDK2_GLYPH_WIDTH * Scale);
  PkgHdr->FontStyle         = 0;
  CopyMem (PkgHdr->FontFamily, FontName, NameBytes);

  Ptr = Dst + HdrSize;

  /* Map control characters 0x0001..0x001F to space (0x0020) so HII string checks never fail. */
  DupBlk.Header.BlockType = EFI_HII_GIBT_DUPLICATE;
  DupBlk.CharValue        = L' ';
  for (Idx = 0U; Idx < PABL_FONT_CTRL_COUNT; Idx++) {
    CopyMem (Ptr, &DupBlk, sizeof (DupBlk));
    Ptr += sizeof (DupBlk);
  }

  /* Emit 0x0020..0x007E scaled 1-bit glyphs (row-major, MSB = leftmost pixel). */
  *Ptr++     = EFI_HII_GIBT_GLYPHS_DEFAULT;
  GlyphCount = (UINT16)EDK2_ASCII_COUNT;
  CopyMem (Ptr, &GlyphCount, sizeof (GlyphCount));
  Ptr += sizeof (GlyphCount);

  for (Idx = 0U; Idx < EDK2_ASCII_COUNT; Idx++) {
    for (SrcY = 0U; SrcY < EDK2_GLYPH_HEIGHT; SrcY++) {
      UINT8 SrcRow = mEdk2Ascii8x19[Idx][SrcY];
      ZeroMem (ScaledRow, Scale);
      if (SrcRow != 0U) {
        for (DstX = 0U; DstX < (EDK2_GLYPH_WIDTH * Scale); DstX++) {
          UINT32 SrcX = DstX / Scale;
          if ((SrcRow & (UINT8)(0x80U >> SrcX)) != 0U) {
            ScaledRow[DstX >> 3U] |= (UINT8)(0x80U >> (DstX & 7U));
          }
        }
      }
      for (RepY = 0U; RepY < Scale; RepY++) {
        CopyMem (Ptr, ScaledRow, Scale);
        Ptr += Scale;
      }
    }
  }

  /* Map 0x007F (DEL) to '?' (0x003F) and terminate glyph stream. */
  DupBlk.Header.BlockType = EFI_HII_GIBT_DUPLICATE;
  DupBlk.CharValue        = L'?';
  CopyMem (Ptr, &DupBlk, sizeof (DupBlk));
  Ptr += sizeof (DupBlk);

  *Ptr++ = EFI_HII_GIBT_END;
  ASSERT ((UINT32)(Ptr - Dst) == PkgSize);
  return Ptr;
}

EFI_STATUS
EFIAPI
FontDxeInitialize (
  IN EFI_HANDLE        ImageHandle,
  IN EFI_SYSTEM_TABLE  *SystemTable
  )
{
  EFI_STATUS                   Status;
  EFI_HII_DATABASE_PROTOCOL    *HiiDatabase;
  UINT32                       TotalSize;
  UINT32                       Scale;
  EFI_HII_PACKAGE_LIST_HEADER  *PkgList;
  UINT8                        *Cursor;
  EFI_HII_PACKAGE_HEADER       EndPkg;
  EFI_HII_HANDLE               HiiHandle;

  (VOID)ImageHandle;
  (VOID)SystemTable;

  HiiDatabase = NULL;
  Status = gBS->LocateProtocol (
                  &gEfiHiiDatabaseProtocolGuid,
                  NULL,
                  (VOID **)&HiiDatabase
                  );
  if (EFI_ERROR (Status) || (HiiDatabase == NULL)) {
    DEBUG ((EFI_D_ERROR, "FontDxe: LocateProtocol(HiiDatabase) failed: %r\n", Status));
    return EFI_ERROR (Status) ? Status : EFI_NOT_FOUND;
  }

  TotalSize = (UINT32)sizeof (EFI_HII_PACKAGE_LIST_HEADER);
  for (Scale = PABL_FONT_MIN_SCALE; Scale <= PABL_FONT_MAX_SCALE; Scale++) {
    TotalSize += ComputeScaledFontPkgSize (Scale, mScaledFontNames[Scale - PABL_FONT_MIN_SCALE]);
  }
  TotalSize += (UINT32)sizeof (EFI_HII_PACKAGE_HEADER);

  PkgList = (EFI_HII_PACKAGE_LIST_HEADER *)AllocateZeroPool (TotalSize);
  if (PkgList == NULL) {
    return EFI_OUT_OF_RESOURCES;
  }

  CopyGuid (&PkgList->PackageListGuid, &mPablScaledFontPkgListGuid);
  PkgList->PackageLength = TotalSize;

  Cursor = (UINT8 *)(PkgList + 1);
  for (Scale = PABL_FONT_MIN_SCALE; Scale <= PABL_FONT_MAX_SCALE; Scale++) {
    Cursor = EmitScaledFontPkg (Cursor, Scale, mScaledFontNames[Scale - PABL_FONT_MIN_SCALE]);
  }

  EndPkg.Length = (UINT32)sizeof (EFI_HII_PACKAGE_HEADER);
  EndPkg.Type   = EFI_HII_PACKAGE_END;
  CopyMem (Cursor, &EndPkg, sizeof (EndPkg));
  Cursor += sizeof (EndPkg);
  ASSERT ((UINT32)(Cursor - (UINT8 *)PkgList) == TotalSize);

  HiiHandle = NULL;
  Status = HiiDatabase->NewPackageList (
                          HiiDatabase,
                          PkgList,
                          NULL,
                          &HiiHandle
                          );
  FreePool (PkgList);

  if (EFI_ERROR (Status)) {
    DEBUG ((EFI_D_ERROR, "FontDxe: NewPackageList failed: %r\n", Status));
    return Status;
  }

  return EFI_SUCCESS;
}
