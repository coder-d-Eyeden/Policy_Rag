import pymupdf as fitz
import os


pdf_path1 = os.path.join(
    "documents",
    "compendium_vol_I.pdf"
)

pdf_path2 = os.path.join(
    "documents",
    "compendium_vol_II.pdf"
)

pdf_path3 = os.path.join(
    "documents",
    "compendium_vol_III.pdf"
)


doc = fitz.open(pdf_path1)


extracted_dict = []
j = 1

for page_num in range(7, 15):

    page = doc[page_num]

    tables = page.find_tables()

    for table in tables.tables:

        data = table.extract()

        heading = data[0]
        rows = data[1:]

        for row in rows:

            row_dict = {}

            for i in range(len(heading)):

                row_dict["Doc Name"] = pdf_path1
                row_dict["new_id"] = j

                row_dict[heading[i]] = row[i]

            extracted_dict.append(row_dict)

            j += 1


starting_page = 14

list_page = []

for i in range(len(extracted_dict)):

    pages = extracted_dict[i]["Page No."].split("-")

    pages = [
        starting_page + int(x.strip())
        for x in pages
    ]

    list_page.append(pages)


print(list_page)


output = []

chunk_size = 6000
overlap = 500


for i in range(len(list_page)):

    if len(list_page[i]) == 1:

        start_page = end_page = list_page[i][0]

    else:

        start_page = list_page[i][0]
        end_page = list_page[i][1]


    content = ""

    for page_num in range(start_page, end_page + 1):

        page = doc[page_num]

        content += page.get_text() + "\n"


    # Create overlapping chunks

    start = 0
    chunk_no = 1

    while start < len(content):

        end = start + chunk_size

        chunk = content[start:end].strip()

        if chunk:

            metadata = extracted_dict[i].copy()
            metadata["chunk"] = chunk_no

            output.append({
                "Content": chunk,
                "Meta_data": metadata
            })

        # Move forward while keeping overlap
        start += chunk_size - overlap
        chunk_no += 1


print(output[0])