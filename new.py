import os

# Folders to ignore so the tree stays clean
IGNORE = {'venv', '__pycache__', '.git', '.idea', '.vscode', 'node_modules', '.pytest_cache', 'migrations'}

def generate_tree_string(startpath, prefix=""):
    tree_str = ""
    try:
        items = sorted(os.listdir(startpath))
    except PermissionError:
        return tree_str
    
    # Filter out ignored items and hidden files (like .env)
    items = [i for i in items if i not in IGNORE and not (i.startswith('.') and i != '.env')]
    
    for i, item in enumerate(items):
        path = os.path.join(startpath, item)
        is_last = (i == len(items) - 1)
        
        # Add the branch symbol
        tree_str += prefix + ("└── " if is_last else "├── ") + item + "\n"
        
        # If it's a directory, recurse into it
        if os.path.isdir(path):
            tree_str += generate_tree_string(path, prefix + ("    " if is_last else "│   "))
            
    return tree_str

if __name__ == "__main__":
    output_filename = "folder_structure.txt"
    
    # Start the tree
    final_output = "project/\n" + generate_tree_string(".")
    
    # Write to file
    with open(output_filename, "w", encoding="utf-8") as f:
        f.write(final_output)
        
    print(f"✅ Successfully saved the folder structure to '{output_filename}'")