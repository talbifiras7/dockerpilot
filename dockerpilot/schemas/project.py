from pydantic import BaseModel, Field

class ScannedFile(BaseModel):
    """
    Represents a scanned file with its path and content.
    """
    path: str = Field(..., description="The path of the scanned file.")
    size: int = Field(..., description="The size of the scanned file in bytes.")
    
    
class ProjectScan(BaseModel):
    """
    Represents a project scan with its name and scanned files.
    """
    files: list[ScannedFile] = Field(..., description="A list of scanned files in the project.")
    sensitive_count: int=0
    skipped_dir_count: int=0
